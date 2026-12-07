/**
 * Awesome UI Kit (v3.19.0) Component Inventory
 * Source: E:/code/awesome-ui/react/*.tsx & E:/code/awesome-ui/llms.txt
 */
export const AWESOME_UI_MANIFEST = [
  { id: 0, name: "UiIcon", file: "UiIcon.tsx", usage: "All icons across navigation, KPI cards, tiles, drawers, modals" },
  { id: 10, name: "ThemeToggle", file: "ThemeToggle.tsx", usage: "3-state Auto/Light/Dark switcher in header and auth screen" },
  { id: 11, name: "StatusIndicator", file: "StatusIndicator.tsx", usage: "Cluster & API connectivity health badge in sidebar and header" },
  { id: 17, name: "CodeBlock", file: "CodeBlock.tsx", usage: "Raw evidence JSON inspection & one-click copy in EvidenceDrawer" },
  { id: 20, name: "CommandPalette", file: "CommandPalette.tsx", usage: "Global Cmd/Ctrl+K search, site jump & quick-action palette" },
  { id: 21, name: "ToastStack", file: "ToastStack.tsx", usage: "Sticky success/error notifications & hover-paused info toasts" },
  { id: 26, name: "StreamingProgressBar", file: "StreamingProgressBar.tsx", usage: "Active dispatch job progress bar in QueueView" },
  { id: 27, name: "EmptyState", file: "EmptyState.tsx", usage: "Structured empty state cards in AI inspection, manual & history views" },
  { id: 28, name: "AgentStepTimeline", file: "AgentStepTimeline.tsx", usage: "Execution step trace timeline inside EvidenceDrawer" },
  { id: 32, name: "StatCard", file: "StatCard.tsx", usage: "Overview, Manual, History & Multi-currency balance KPI cards" },
  { id: 33, name: "DataTable", file: "DataTable.tsx", usage: "Sortable tables in Tasks table mode, Runs, Queue & Balance ledger" },
  { id: 39, name: "ConfirmDialog", file: "ConfirmDialog.tsx", usage: "Destructive confirmations (delete site/credential, bulk open/run)" },
  { id: 46, name: "SideDrawer", file: "SideDrawer.tsx", usage: "SiteDetailDrawer, EvidenceDrawer, and responsive mobile SideNav drawer" },
  { id: 55, name: "Tabs", file: "Tabs.tsx", usage: "BatchConfig panels, SiteDetailDrawer 5 tabs, EvidenceDrawer 4 tabs" },
  { id: 62, name: "AlertBanner", file: "AlertBanner.tsx", usage: "Auth errors, AI fallback alerts, Health summary & Danger Zone warnings" },
  { id: 67, name: "ToggleSwitch", file: "ToggleSwitch.tsx", usage: "Site enabled state, AI inspector/fallback & Telegram notify toggles" },
  { id: 69, name: "SearchInput", file: "SearchInput.tsx", usage: "Topbar Cmd+K launcher and live debounced search in Tasks & Manual views" },
  { id: 70, name: "Tag", file: "Tag.tsx", usage: "Site category/node/mode tags and interactive multi-tag picker" },
  { id: 79, name: "SideNav", file: "SideNav.tsx", usage: "Grouped primary sidebar navigation with live pending/alert badges" },
  { id: 80, name: "PageHeader", file: "PageHeader.tsx", usage: "Consistent page headers with status indicator and primary actions" },
  { id: 87, name: "SegmentBreakdownBars", file: "SegmentBreakdownBars.tsx", usage: "Failure & suppression root-cause distribution in HealthView" },
  { id: 111, name: "ServiceStatusList", file: "ServiceStatusList.tsx", usage: "Multi-node online/offline status & DB authority checks" },
  { id: 114, name: "StatusCountTabs", file: "StatusCountTabs.tsx", usage: "Status filter tabs with live parity counts in Tasks & Manual views" },
  { id: 164, name: "ApiKeyTable", file: "ApiKeyTable.tsx", usage: "Keychain credentials table with copy/revoke actions" },
  { id: 217, name: "AnimatedCounter", file: "AnimatedCounter.tsx", usage: "Animated numeric counters for headline stats" },
  { id: 229, name: "NoResultsState", file: "NoResultsState.tsx", usage: "Filtered zero-result state with instant clear-filters action" },
  { id: 244, name: "AgentModelFallbackList", file: "AgentModelFallbackList.tsx", usage: "AI inspector primary -> fallback routing visualizer in BatchConfig" },
  { id: 251, name: "MetricLineChart", file: "MetricLineChart.tsx", usage: "Interactive 14-day check-in success & failure trend chart" },
] as const;
