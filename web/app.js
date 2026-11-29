/**
 * Daily Check-in Master Application (CheckinHub)
 * True gethomepage/homepage Visual Language + New-API Console Architecture
 * Awesome UI Kit Native Components + Standard UiIcon (Tabler Visuals)
 * 100% Strict CSP Safe (Zero Inline Styles)
 */

const esc = (value) => String(value ?? "").replace(
  /[&<>"']/g,
  (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[char],
);

// chip 计数后缀剥离的唯一实现：文案形如 "值 (计数 · 备注)"，括号内可为任意内容。
// 旧 \(\d+\)$ 只认纯数字尾，在 "mac (114 · 待签113)" 上必然匹配失败 → 残留脏值
// （2026-11-07 面板节点筛选恒空集的根因；组件高亮与三处 select 解析共用）。
function stripCountSuffix(raw) {
  return String(raw ?? "").replace(/\s*\([^)]*\)\s*$/, "").trim();
}
function parseChipValue(raw) {
  return stripCountSuffix(raw) || "全部";
}

/* ==========================================================================
   Awesome UI Kit · Standard UiIcon Engine (Tabler Geometry, MIT License)
   ========================================================================== */

const ICONS = {
  'activity': '<path d="M3 12h4l3 8 4-16 3 8h4"/>',
  'alert-triangle': '<path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/>',
  'arrow-down': '<path d="m6 9 6 6 6-6"/>',
  'arrow-left': '<path d="m15 6-6 6 6 6"/>',
  'arrow-right': '<path d="m9 6 6 6-6 6"/>',
  'arrow-up': '<path d="m6 15 6-6 6 6"/>',
  'arrow-left-right': '<path d="m8 7 4-4 4 4m0 10-4 4-4-4m4-14v14"/>',
  'arrows-sort': '<path d="m3 9 4-4 4 4m-4 10V5m14 4-4 4-4-4m4-4v14"/>',
  'bot': '<rect x="4" y="8" width="16" height="12" rx="2"/><path d="M2 14h2m16 0h2M9 13v2m6-2v2M9 4h6m-3-2v2"/>',
  'calendar': '<rect x="4" y="5" width="16" height="16" rx="2"/><path d="M16 3v4M8 3v4M4 11h16"/>',
  'chart-bar': '<path d="M3 3v18h18M7 16v-3m4 3v-6m4 6V8m4 8v-9"/>',
  'check': '<path d="m5 12 4 4L19 6"/>',
  'check-circle': '<circle cx="12" cy="12" r="9"/><path d="m8 12 2.5 2.5L16 9"/>',
  'chevron-down': '<path d="m6 9 6 6 6-6"/>',
  'chevron-left': '<path d="m14 6-6 6 6 6"/>',
  'chevron-right': '<path d="m10 6 6 6-6 6"/>',
  'circle-x': '<circle cx="12" cy="12" r="9"/><path d="m9 9 6 6m0-6-6 6"/>',
  'clipboard-list': '<path d="M9 5H7a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V7a2 2 0 0 0-2-2h-2"/><rect x="9" y="3" width="6" height="4" rx="1"/><path d="M9 12h6m-6 4h6"/>',
  'clock': '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 3"/>',
  'code': '<path d="m8 9-3 3 3 3m8-6 3 3-3 3M14 5l-4 14"/>',
  'coin': '<circle cx="12" cy="12" r="9"/><path d="M14.8 9A2 2 0 0 0 13 8h-2a2 2 0 1 0 0 4h2a2 2 0 1 1 0 4h-2a2 2 0 0 1-1.8-1"/><path d="M12 6v2m0 8v2"/>',
  'copy': '<rect x="8" y="8" width="11" height="11" rx="2"/><path d="M16 8V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2"/>',
  'edit': '<path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"/><path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"/>',
  'eye': '<path d="M2.5 12s3.5-6 9.5-6 9.5 6 9.5 6-3.5 6-9.5 6-9.5-6Z"/><circle cx="12" cy="12" r="2.5"/>',
  'eye-off': '<path d="M9.88 9.88a3 3 0 1 0 4.24 4.24m-3.12-6.36A9.75 9.75 0 0 1 12 5.5c4.76 0 8.27 3.32 9.5 6.5a11.99 11.99 0 0 1-3.18 4.36M6.53 6.53C4.24 7.92 2.76 10.15 2.5 12c1.23 3.18 4.74 6.5 9.5 6.5 1.57 0 3.03-.36 4.35-1m3.65 3.65L2 2"/>',
  'external-link': '<path d="M14 5h5v5M19 5l-8 8M19 14v3a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2h3"/>',
  'file-text': '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6m-4 5H8m8 4H8m2-8H8"/>',
  'gift': '<rect x="3" y="8" width="18" height="4" rx="1"/><path d="M12 8v13m7-9v7a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2v-7m2.5-4a2.5 2.5 0 0 1 0-5A4.8 4.8 0 0 1 12 8a4.8 4.8 0 0 1 4.5-5 2.5 2.5 0 0 1 0 5"/>',
  'git-branch': '<path d="M6 3v12a3 3 0 0 0 3 3h6a3 3 0 0 0 3-3V9"/><circle cx="6" cy="3" r="2"/><circle cx="18" cy="7" r="2"/><circle cx="12" cy="18" r="2"/>',
  'globe': '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18"/>',
  'history': '<path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8m0-5v5h5m4-1v5l3 2"/>',
  'image': '<rect x="3" y="4" width="18" height="16" rx="2"/><circle cx="8.5" cy="9" r="1.5"/><path d="m21 15-4-4L5 20"/>',
  'key': '<circle cx="8" cy="15" r="4"/><path d="m10.85 12.15 7.15-7.15m0 0h4v4h-2v2h-2v-2"/>',
  'layers': '<path d="m12 3 9 5-9 5-9-5 9-5Zm-9 9 9 5 9-5m-18 4 9 5 9-5"/>',
  'loader': '<path d="M12 3v3m0 12v3M3 12h3m12 0h3M5.6 5.6l2.1 2.1m8.6 8.6 2.1 2.1m0-12.8-2.1 2.1m-8.6 8.6-2.1 2.1"/>',
  'lock': '<rect x="5" y="10" width="14" height="11" rx="2"/><path d="M8 10V7a4 4 0 0 1 8 0v3"/>',
  'moon': '<path d="M20 15.5A8 8 0 0 1 8.5 4 8 8 0 0 0 20 15.5Z"/>',
  'monitor': '<rect x="3" y="4" width="18" height="13" rx="2"/><path d="M8 21h8m-4-4v4"/>',
  'paperclip': '<path d="m20 11-7.5 7.5a5 5 0 0 1-7-7L13 4a3.5 3.5 0 0 1 5 5l-7.5 7.5a2 2 0 0 1-3-3L14 7"/>',
  'play': '<polygon points="6 3 20 12 6 21 6 3"/>',
  'plus': '<path d="M12 5v14M5 12h14"/>',
  'refresh': '<path d="M20 11a8 8 0 0 0-14.5-4L3 10m0-5v5h5M4 13a8 8 0 0 0 14.5 4L21 14m0 5v-5h-5"/>',
  'search': '<circle cx="11" cy="11" r="8"/><path d="m21 21-4.35-4.35"/>',
  'send': '<path d="m22 2-7 20-4-9-9-4Z"/><path d="M22 2 11 13"/>',
  'database': '<ellipse cx="12" cy="5" rx="9" ry="3"/><path d="M3 5V19A9 3 0 0 0 21 19V5"/><path d="M3 12A9 3 0 0 0 21 12"/>',
  'info-circle': '<circle cx="12" cy="12" r="10"/><path d="M12 16v-4m0-4h.01"/>',
  'settings': '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1 0 2.83 2 2 0 0 1-2.83 0l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-2 2 2 2 0 0 1-2-2v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83 0 2 2 0 0 1 0-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1-2-2 2 2 0 0 1 2-2h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 0-2.83 2 2 0 0 1 2.83 0l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 2-2 2 2 0 0 1 2 2v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 0 2 2 0 0 1 0 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 2 2 2 2 0 0 1-2 2h-.09a1.65 1.65 0 0 0-1.51 1z"/>',
  'shield': '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/>',
  'shield-check': '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><path d="m9 12 2 2 4-4"/>',
  'shield-alert': '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><path d="M12 8v4m0 4h.01"/>',
  'sparkles': '<path d="m12 3-1.2 4.8L6 9l4.8 1.2L12 15l1.2-4.8L18 9l-4.8-1.2L12 3Z"/><path d="m19 15-.6 2.4L16 18l2.4.6L19 21l.6-2.4L22 18l-2.4-.6L19 15Z"/>',
  'square': '<rect x="6" y="6" width="12" height="12" rx="1"/>',
  'sun': '<circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M2 12h2m16 0h2M4.9 4.9l1.4 1.4m11.4 11.4 1.4 1.4m0-14.2-1.4 1.4M6.3 17.7l-1.4 1.4"/>',
  'target': '<circle cx="12" cy="12" r="10"/><circle cx="12" cy="12" r="6"/><circle cx="12" cy="12" r="2"/>',
  'thumbs-down': '<path d="M7 10v10H5a2 2 0 0 1-2-2v-6a2 2 0 0 1 2-2h2Zm0 0 3-7a2 2 0 0 1 2 2v3h6a2 2 0 0 1 2 2l-1 7a2 2 0 0 1-2 2h-7l-3-3"/>',
  'thumbs-up': '<path d="M7 14V4a2 2 0 0 1 2-2h2l1 6h6a2 2 0 0 1 2 2l-1 7a2 2 0 0 1-2 2H9l-2-3H5a2 2 0 0 1-2-2v-6a2 2 0 0 1 2-2h2"/>',
  'tool': '<path d="M14.7 6.3a4 4 0 0 0-5.4 5.4L4 17l3 3 5.3-5.3a4 4 0 0 0 5.4-5.4l-2.2 2.2-2.7-.7-.7-2.7 2.2-2.2Z"/>',
  'trash': '<path d="M3 6h18m-2 0v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2m-6 5v6m4-6v6"/>',
  'trending-up': '<path d="m22 7-8.5 8.5-5-5L2 17"/><path d="M16 7h6v6"/>',
  'user': '<path d="M19 21v-2a4 4 0 0 0-4-4H9a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/>',
  'user-check': '<path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><polyline points="16 11 18 13 22 9"/>',
  'undo': '<path d="M3 7v6h6"/><path d="M21 17a9 9 0 0 0-9-9 9 9 0 0 0-6 2.3L3 13"/>',
  'x': '<path d="m6 6 12 12M18 6 6 18"/>',
  'zap': '<polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/>'
};

const VALID_ICON_NAMES = new Set(Object.keys(ICONS));

function uiIcon(name, { size = 18, strokeWidth = 1.8, label = '', className = '' } = {}) {
  if (!VALID_ICON_NAMES.has(name)) return '';
  const aria = label ? `aria-label="${esc(label)}"` : 'aria-hidden="true"';
  const cls = className ? `ui-icon ${esc(className)}` : 'ui-icon';
  return `<svg width="${esc(size)}" height="${esc(size)}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="${esc(strokeWidth)}" stroke-linecap="round" stroke-linejoin="round" class="${cls}" ${aria}>${ICONS[name] || ''}</svg>`;
}

class UiIconElement extends HTMLElement {
  static get observedAttributes() { return ["name", "size", "stroke-width", "class", "label"]; }
  connectedCallback() { this.render(); }
  attributeChangedCallback() { this.render(); }
  render() {
    const name = this.getAttribute("name") || "";
    const size = this.getAttribute("size") || 18;
    const strokeWidth = this.getAttribute("stroke-width") || 1.8;
    const label = this.getAttribute("label") || "";
    const className = this.getAttribute("class") || "";
    this.innerHTML = uiIcon(name, { size, strokeWidth, label, className });
  }
}
if (!customElements.get("ui-icon")) {
  customElements.define("ui-icon", UiIconElement);
}

/* ==========================================================================
   Dedicated High-Fidelity Vector SVG Icon Library (gethomepage style)
   ========================================================================== */

function getServiceSvgIcon(name, provider) {
  const n = (name || "").toLowerCase();
  const p = (provider || "").toLowerCase();

  if (p.includes("wisart") || n.includes("wisart") || n.includes("图片")) {
    return `<svg viewBox="0 0 24 24" fill="none" stroke="#60a5fa" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M15 4V2m0 20v-2M8 9l-2-2m12 12-2-2m0-12 2-2M6 19l2-2"/><path d="m14 10-8.5 8.5a2.12 2.12 0 1 1-3-3L11 7"/><circle cx="16" cy="8" r="2" fill="#3b82f6" fill-opacity="0.4"/></svg>`;
  }
  if (n.includes("linux") || n.includes("linuxdo")) {
    return `<svg viewBox="0 0 24 24" fill="none" stroke="#f59e0b" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 2a5 5 0 0 0-5 5v3a5 5 0 0 0 10 0V7a5 5 0 0 0-5-5z" fill="#f59e0b" fill-opacity="0.2"/><path d="M4 17a4 4 0 0 0 4 4h8a4 4 0 0 0 4-4v-3a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v3z"/><circle cx="9" cy="7" r="1" fill="#ffffff"/><circle cx="15" cy="7" r="1" fill="#ffffff"/></svg>`;
  }
  if (n.includes("v2ex")) {
    return `<svg viewBox="0 0 24 24" fill="none" stroke="#e2e8f0" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m4 6 8 12 8-12" fill="#334155" fill-opacity="0.5"/><path d="m9 6 3 5 3-5"/></svg>`;
  }
  if (n.includes("openai") || n.includes("gpt") || n.includes("chat") || n.includes("ai")) {
    return `<svg viewBox="0 0 24 24" fill="none" stroke="#10b981" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 2v20M2 12h20M4.93 4.93l14.14 14.14M19.07 4.93 4.93 19.07" stroke="#10b981" stroke-opacity="0.6"/><circle cx="12" cy="12" r="4" fill="#10b981" fill-opacity="0.3"/></svg>`;
  }
  if (n.includes("github") || n.includes("git")) {
    return `<svg viewBox="0 0 24 24" fill="none" stroke="#cbd5e1" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M9 19c-5 1.5-5-2.5-7-3m14 6v-3.87a3.37 3.37 0 0 0-.94-2.61c3.14-.35 6.44-1.54 6.44-7A5.44 5.44 0 0 0 20 4.77 5.07 5.07 0 0 0 19.91 1S18.73.65 16 2.48a13.38 13.38 0 0 0-7 0C6.27.65 5.09 1 5.09 1A5.07 5.07 0 0 0 5 4.77a5.44 5.44 0 0 0-1.5 3.78c0 5.42 3.3 6.61 6.44 7A3.37 3.37 0 0 0 9 18.13V22" fill="#64748b" fill-opacity="0.3"/></svg>`;
  }
  if (n.includes("cloudflare") || n.includes("cf")) {
    return `<svg viewBox="0 0 24 24" fill="none" stroke="#f97316" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z" fill="#f97316" fill-opacity="0.2"/><path d="m9 12 2 2 4-4"/></svg>`;
  }
  if (n.includes("nodeseek") || n.includes("node") || n.includes("host")) {
    return `<svg viewBox="0 0 24 24" fill="none" stroke="#06b6d4" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect width="20" height="8" x="2" y="2" rx="2" ry="2" fill="#06b6d4" fill-opacity="0.2"/><rect width="20" height="8" x="2" y="14" rx="2" ry="2" fill="#06b6d4" fill-opacity="0.2"/><line x1="6" x2="6.01" y1="6" y2="6"/><line x1="6" x2="6.01" y1="18" y2="18"/></svg>`;
  }
  if (n.includes("juejin") || n.includes("gold")) {
    return `<svg viewBox="0 0 24 24" fill="none" stroke="#3b82f6" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="12 2 2 7 12 12 22 7 12 2" fill="#3b82f6" fill-opacity="0.3"/><polyline points="2 17 12 22 22 17"/><polyline points="2 12 12 17 22 12"/></svg>`;
  }
  if (p.includes("api") || n.includes("api")) {
    return `<svg viewBox="0 0 24 24" fill="none" stroke="#a855f7" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M13 2 3 14h9l-1 8 10-12h-9l1-8z" fill="#a855f7" fill-opacity="0.3"/></svg>`;
  }
  if (p.includes("browser") || p.includes("stealth") || p.includes("cdp")) {
    return `<svg viewBox="0 0 24 24" fill="none" stroke="#06b6d4" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10" fill="#06b6d4" fill-opacity="0.15"/><line x1="2" x2="22" y1="12" y2="12"/><path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"/></svg>`;
  }
  return `<svg viewBox="0 0 24 24" fill="none" stroke="#3b82f6" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="3" fill="#3b82f6" fill-opacity="0.3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1 0 2.83 2 2 0 0 1-2.83 0l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-2 2 2 2 0 0 1-2-2v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83 0 2 2 0 0 1 0-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1-2-2 2 2 0 0 1 2-2h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 0-2.83 2 2 0 0 1 2.83 0l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 2-2 2 2 0 0 1 2 2v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 0 2 2 0 0 1 0 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 2 2 2 2 0 0 1-2 2h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg>`;
}

function categorizeSite(task) {
  const n = (task.name || "").toLowerCase();
  const p = (task.provider || "").toLowerCase();

  if (task.site_health_status === "suppressed" || task.status === "failed" || task.status === "FAIL") {
    return "熔断与异常待办 (Circuit Broken & Diagnostics)";
  }
  if (n.includes("openai") || n.includes("gpt") || n.includes("claude") || n.includes("ai") || p.includes("wisart") || n.includes("wisart")) {
    return "AI 助手与公益服务 (AI & Non-Profit Services)";
  }
  if (n.includes("linux") || n.includes("v2ex") || n.includes("node") || n.includes("host") || n.includes("juejin") || n.includes("git")) {
    return "开发者社区与站点 (Developer Communities)";
  }
  return "自动化引擎与协议 (Automated Engines & Protocols)";
}

function getCategoryIconName(category) {
  if (category.includes("熔断")) return "shield-alert";
  if (category.includes("AI 助手")) return "bot";
  if (category.includes("开发者")) return "globe";
  return "zap";
}

/* ==========================================================================
   Awesome UI Web Components Definitions (Strict CSP Safe)
   ========================================================================== */

class StatusIndicator extends HTMLElement {
  static get observedAttributes() { return ["status", "label", "ping-ms", "show-dot"]; }
  connectedCallback() { this.render(); }
  attributeChangedCallback() { this.render(); }
  render() {
    const status = this.getAttribute("status") || "online";
    const label = esc(this.getAttribute("label") || (status === "busy" ? "Busy" : status === "error" ? "Error" : status === "offline" ? "Offline" : status === "connecting" ? "Connecting" : "Online"));
    const pingMs = this.getAttribute("ping-ms");
    const showDot = this.getAttribute("show-dot") !== "false";

    this.innerHTML = `
      <div class="ui-status-indicator ${esc(status)}">
        ${showDot ? `
          <span class="ui-status-dot-wrap">
            <span class="ui-status-ping ${esc(status)}"></span>
            <span class="ui-status-dot ${esc(status)}"></span>
          </span>
        ` : ""}
        <span class="ui-status-label">${label}</span>
        ${pingMs !== null && pingMs !== undefined ? `<span class="ui-status-ping-text font-mono">(${esc(pingMs)}ms)</span>` : ""}
      </div>
    `;
  }
}
if (!customElements.get("status-indicator")) customElements.define("status-indicator", StatusIndicator);

class ThemeToggle extends HTMLElement {
  static get observedAttributes() { return ["storage-key"]; }
  connectedCallback() {
    this.storageKey = this.getAttribute("storage-key") || "daily-checkin-theme";
    this.mode = localStorage.getItem(this.storageKey) || "auto";
    this.render();
    this.applyTheme(this.mode);
    this.bindEvents();
  }
  resolveTheme(m) {
    if (m === "light" || m === "dark") return m;
    const hour = new Date().getHours();
    const isNight = window.matchMedia("(prefers-color-scheme: dark)").matches || hour >= 19 || hour < 7;
    return isNight ? "dark" : "light";
  }
  applyTheme(nextMode) {
    this.mode = nextMode;
    const resolved = this.resolveTheme(nextMode);
    document.documentElement.dataset.theme = nextMode;
    document.documentElement.dataset.resolvedTheme = resolved;
    document.documentElement.classList.toggle("dark", resolved === "dark");
    localStorage.setItem(this.storageKey, nextMode);
    this.updateActiveButtons();
    this.dispatchEvent(new CustomEvent("change", { detail: { mode: nextMode, resolved }, bubbles: true }));
  }
  updateActiveButtons() {
    this.querySelectorAll("[data-mode]").forEach((btn) => {
      if (btn.dataset.mode === this.mode) btn.classList.add("active");
      else btn.classList.remove("active");
    });
  }
  render() {
    this.innerHTML = `
      <div class="ui-theme-toggle">
        <button type="button" class="ui-theme-btn" data-mode="auto" title="跟随系统主题">${uiIcon("sparkles", { size: 13 })}<span>自动</span></button>
        <button type="button" class="ui-theme-btn" data-mode="light" title="浅色模式">${uiIcon("sun", { size: 13 })}<span>浅色</span></button>
        <button type="button" class="ui-theme-btn" data-mode="dark" title="深色模式">${uiIcon("moon", { size: 13 })}<span>深色</span></button>
      </div>
    `;
  }
  bindEvents() {
    this.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-mode]");
      if (!btn) return;
      this.applyTheme(btn.dataset.mode);
    });
  }
}
if (!customElements.get("theme-toggle")) customElements.define("theme-toggle", ThemeToggle);

class PromptChips extends HTMLElement {
  static get observedAttributes() { return ["suggestions", "active"]; }
  connectedCallback() {
    this.render();
    if (!this._eventsBound) {
      this._eventsBound = true;
      this.bindEvents();
    }
  }
  attributeChangedCallback() { this.render(); }
  render() {
    let items = [];
    try { items = JSON.parse(this.getAttribute("suggestions") || "[]"); } catch { items = []; }
    const active = this.getAttribute("active") || "";
    const activeClean = stripCountSuffix(active);
    this.innerHTML = `
      <div class="ui-prompt-chips" role="radiogroup">
        ${items.map((item) => {
          const itemClean = stripCountSuffix(item);
          const isAct = item === active || (activeClean !== "" && itemClean === activeClean);
          return `
            <button type="button" class="ui-chip-btn ${isAct ? "active" : ""}" data-chip="${esc(item)}" role="radio" aria-checked="${isAct ? "true" : "false"}">
              ${esc(item)}
            </button>
          `;
        }).join("")}
      </div>
    `;
  }
  bindEvents() {
    this.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-chip]");
      if (!btn) return;
      const chipValue = btn.dataset.chip;
      this.setAttribute("active", chipValue);
      this.dispatchEvent(new CustomEvent("select", { detail: chipValue, bubbles: true }));
    });
  }
}
if (!customElements.get("prompt-chips")) customElements.define("prompt-chips", PromptChips);

/* ==========================================================================
   Awesome UI Kit Helper Utilities
   ========================================================================== */

function debounce(fn, delayMs = 150) {
  let timer = null;
  return function (...args) {
    if (timer) clearTimeout(timer);
    timer = setTimeout(() => {
      timer = null;
      fn.apply(this, args);
    }, delayMs);
  };
}

function isManualTask(task) {
  if (!task) return false;
  const mode = String(task.checkin_mode || "").trim().toLowerCase();
  if (mode === "manual") return true;
  if (mode === "auto") return false;
  const tagsSet = String(task.tags || "")
    .split(",")
    .map(s => s.trim().toLowerCase())
    .filter(Boolean);
  return tagsSet.includes("manual");
}

function isDoneTask(task) {
  return task.status === "done" || task.status === "OK" || task.status === "ALREADY";
}

function isFailedTask(task) {
  return task.status === "failed" || task.status === "FAIL";
}

function isSuppressedTask(task) {
  return task.site_health_status === "suppressed";
}

// 待办与列表过滤共用同一口径：未完成、未失败、且未熔断。
// 熔断站点只出现在「熔断」筛选和健康诊断里，避免计数有数、列表为空。
function isPendingTask(task) {
  return !isDoneTask(task) && !isFailedTask(task) && !isSuppressedTask(task);
}

function applyCredentialKindRules({ kind, accountRow, accountInput, secretLabel, secretInput, storageDesc = "macOS Keychain" }) {
  if (kind === "password") {
    if (accountRow) accountRow.classList.remove("is-hidden");
    if (accountInput) accountInput.required = true;
    if (secretLabel) secretLabel.textContent = `登录密码 * (${storageDesc} 加密存储)`;
    if (secretInput) secretInput.placeholder = "输入站点登录密码...";
  } else {
    if (accountRow) accountRow.classList.add("is-hidden");
    if (accountInput) {
      accountInput.required = false;
      accountInput.value = "";
    }
    if (secretLabel) {
      secretLabel.textContent = kind === "cookie"
        ? `Cookie 字符串 * (${storageDesc} 加密存储)`
        : `API Token / Bearer 令牌 * (${storageDesc} 加密存储)`;
    }
    if (secretInput) {
      secretInput.placeholder = kind === "cookie"
        ? "输入完整 Cookie 字符串 (如 session=...; uid=...)..."
        : "输入 API Token / 密钥...";
    }
  }
}

/* ==========================================================================
   State & App Controller
   ========================================================================== */

const LOCAL_API_HOSTS = new Set([
  "check.example.com",
  "check-api.example.com",
  "check.mangoqwq.com",
  "check-api.mangoqwq.com",
]);
const defaultApiBase = (typeof window !== "undefined" && window.location && LOCAL_API_HOSTS.has(window.location.hostname))
  ? (window.location.port
    ? `${window.location.protocol}//${window.location.hostname}:8765`
    : (window.location.hostname.endsWith("mangoqwq.com")
      ? "https://check-api.mangoqwq.com"
      : "https://check-api.example.com"))
  : "http://127.0.0.1:8765";
const apiBase = window.API_BASE || defaultApiBase;
const SESSION_KEY = "daily-checkin-password";

let state = {
  day: "",
  updated_at: "",
  tasks: [],
  credentials: [],
  runs: [],
  jobs: [],
  history: [],
  dispatch: null,
};

let currentFilter = "全部";
let currentNodeFilter = "全部"; // 平台（执行节点）筛选: "全部" 或 node 名（mac/win…）
let searchQuery = "";
let manualSearchQuery = "";
let manualStatusFilter = "all"; // "all", "pending", "done"
let currentSort = "import_desc"; // import_desc, import_asc, alpha_asc, alpha_desc, status, health
let activeView = "overview";
let serverOnline = true;

const VIEW_TITLES = {
  overview: "控制台总览",
  tasks: "自动签到站点",
  "batch-config": "批次调度与全局配置",
  manual: "人工手动签到专区",
  "site-manage": "新增签到任务站",
  history: "历史趋势与证据",
  queue: "异步作业队列",
  health: "熔断与健康诊断",
  credentials: "Keychain 凭据箱",
  settings: "系统环境与运行状态",
};

const $ = (selector) => document.querySelector(selector);

function apiUrl(path) {
  return `${apiBase.replace(/\/$/, "")}/${path.replace(/^\//, "")}`;
}

function updateServerStatus(st, label, ping) {
  const el = $("#server-status");
  if (!el) return;
  el.setAttribute("status", st);
  if (label) el.setAttribute("label", label);
  if (ping !== undefined) el.setAttribute("ping-ms", String(ping));
}

let toastTimer = null;
let toastShownAt = -1e9;
function hideToast() {
  const toast = $("#message-toast");
  if (toast) toast.classList.remove("is-visible");
  if (toastTimer) {
    clearTimeout(toastTimer);
    toastTimer = null;
  }
}
function showToast(msg, type = "info") {
  const toast = $("#message-toast");
  if (!toast) return;

  if (toastTimer) {
    clearTimeout(toastTimer);
    toastTimer = null;
  }

  // 根据 type 选择合适的 icon
  let iconName = "info-circle";
  if (type === "success" || (!type && /成功|完成|已解锁|已保存|已记录|已入队/.test(msg))) {
    iconName = "check-circle";
    type = "success";
  } else if (type === "error" || (!type && /失败|错误|请提供|未配置|HTTP/.test(msg))) {
    iconName = "alert-triangle";
    type = "error";
  }

  toast.className = `message-toast is-visible toast-${type}`;
  toast.innerHTML = `<ui-icon name="${iconName}" size="16"></ui-icon><span>${esc(msg)}</span><button class="toast-close" type="button" aria-label="确认并关闭">${uiIcon("x", { size: 14 })}</button>`;

  // 结果类(success/error)不自动消失,必须用户点击确认;仅 info 进度类 3.5s 自动消失
  // 显示瞬间记录时间戳:800ms 内忽略点击,防止弹出处正好接住用户上一次操作的点击误关
  toastShownAt = performance.now();
  if (type === "info") {
    toastTimer = setTimeout(() => {
      toast.classList.remove("is-visible");
      toastTimer = null;
    }, 3500);
  }
}

// toast 可见时可交互:点「确认并关闭」按钮手动确认关闭(点 toast 文字区域不关闭,
// 避免删除/确认后紧接的误触把结果提示点没了);悬停暂停 info 进度类自动消失;
// 点击一律拦截,绝不穿透到底层 topbar 按钮。
$("#message-toast")?.addEventListener("click", (e) => {
  e.stopPropagation();
  if (performance.now() - toastShownAt < 800) return;
  if (!e.target.closest(".toast-close")) return;
  hideToast();
});
$("#message-toast")?.addEventListener("mouseenter", () => {
  if (toastTimer) {
    clearTimeout(toastTimer);
    toastTimer = null;
  }
});
$("#message-toast")?.addEventListener("mouseleave", () => {
  const toast = $("#message-toast");
  if (!toast || !toast.classList.contains("is-visible") || toastTimer) return;
  // 仅 info 进度类恢复自动消失;结果类等待用户确认
  if (!toast.classList.contains("toast-info")) return;
  toastTimer = setTimeout(() => {
    toast.classList.remove("is-visible");
    toastTimer = null;
  }, 3500);
});

/* ==========================================================================
   Global In-App Confirm Dialog Modal
   ========================================================================== */

let confirmResolver = null;

function initConfirmDialog() {
  const overlay = $("#confirm-dialog-overlay");
  if (!overlay) return;

  const cancelBtn = $("#confirm-dialog-cancel-btn");
  const confirmBtn = $("#confirm-dialog-confirm-btn");

  const closeDialog = (result) => {
    overlay.classList.remove("is-visible");
    overlay.setAttribute("aria-hidden", "true");
    if (confirmResolver) {
      const resolve = confirmResolver;
      confirmResolver = null;
      resolve(result);
    }
  };

  cancelBtn?.addEventListener("click", () => closeDialog(false));
  confirmBtn?.addEventListener("click", () => closeDialog(true));

  overlay.addEventListener("click", (e) => {
    if (e.target === overlay) closeDialog(false);
  });

  window.addEventListener("keydown", (e) => {
    if (overlay.classList.contains("is-visible") && e.key === "Escape") {
      e.preventDefault();
      closeDialog(false);
    }
  });
}

function showConfirm({
  title = "操作确认",
  message = "确定继续此操作吗？",
  confirmText = "确认",
  cancelText = "取消",
  danger = true,
  icon = "alert-triangle",
} = {}) {
  const overlay = $("#confirm-dialog-overlay");
  if (!overlay) {
    return Promise.resolve(window.confirm ? window.confirm(message) : true);
  }

  if (confirmResolver) {
    confirmResolver(false);
    confirmResolver = null;
  }

  const titleEl = $("#confirm-dialog-title");
  const bodyEl = $("#confirm-dialog-body");
  const iconWrap = $("#confirm-dialog-icon");
  const confirmBtn = $("#confirm-dialog-confirm-btn");
  const cancelBtn = $("#confirm-dialog-cancel-btn");

  if (titleEl) titleEl.textContent = title;
  if (bodyEl) bodyEl.textContent = message;
  if (confirmBtn) {
    confirmBtn.textContent = confirmText;
    confirmBtn.className = danger ? "btn danger sm" : "btn primary sm";
  }
  if (cancelBtn) cancelBtn.textContent = cancelText;
  if (iconWrap) {
    iconWrap.className = danger ? "confirm-dialog-icon" : "confirm-dialog-icon is-info";
    iconWrap.innerHTML = uiIcon(icon, { size: 20 });
  }

  overlay.classList.add("is-visible");
  overlay.setAttribute("aria-hidden", "false");

  return new Promise((resolve) => {
    confirmResolver = resolve;
    cancelBtn?.focus();
  });
}

initConfirmDialog();

async function api(path, payload, method = "POST", isRetry = false) {
  const headers = { "Content-Type": "application/json" };
  const storedPassword = localStorage.getItem(SESSION_KEY);
  if (storedPassword) headers["X-DailyCheckin-Password"] = storedPassword;
  if (state.csrf) headers["X-CSRF-Token"] = state.csrf;

  const url = apiUrl(path);
  const resp = await fetch(url, {
    method,
    headers,
    body: payload ? JSON.stringify(payload) : undefined,
    cache: "no-store",
  });

  if (resp.status === 401) {
    showTokenGate();
    throw new Error("请提供有效的控制台访问密码");
  }

  // Auto-heal on CSRF mismatch: transparently fetch new state and retry once
  if (resp.status === 403 && !isRetry) {
    try {
      const errJson = await resp.clone().json();
      if (errJson.error === "csrf") {
        const freshState = await api("/api/state", null, "GET", true);
        if (freshState && freshState.csrf) {
          state = freshState;
          return await api(path, payload, method, true);
        }
      }
    } catch {}
  }

  if (!resp.ok) {
    let errMessage = `HTTP ${resp.status}`;
    try {
      const errJson = await resp.json();
      if (errJson.error) errMessage = errJson.error;
    } catch {}
    throw new Error(errMessage);
  }

  return await resp.json();
}

let isLoadingState = false;
let pollingTimer = null;

function scheduleNextLoad(delayMs) {
  if (pollingTimer) clearTimeout(pollingTimer);
  pollingTimer = setTimeout(async () => {
    await load();
  }, delayMs);
}

async function load() {
  if (isLoadingState) return;
  isLoadingState = true;
  const t0 = performance.now();
  try {
    const data = await api("/api/state", null, "GET");
    const ping = Math.round(performance.now() - t0);
    state = data;
    serverOnline = true;
    applyOptimisticToggles();
    applyOptimisticDeletes();
    updateServerStatus("online", "API 正常", ping);
    render();
  } catch (error) {
    if (error?.message === "请提供有效的控制台访问密码") {
      serverOnline = true;
      updateServerStatus("busy", "需解锁");
    } else {
      serverOnline = false;
      updateServerStatus("offline", "API 离线");
    }
    console.error("Failed to load state:", error);
  } finally {
    isLoadingState = false;
    // Adaptive polling: while jobs are queued/delivering/running poll at 2s,
    // otherwise 10s. Don't fast-poll a failing API based on stale job state.
    const hasActiveJobs = serverOnline && (state?.jobs || []).some(
      (j) => j.status === "queued" || j.status === "delivering" || j.status === "running"
    );
    scheduleNextLoad(hasActiveJobs ? 2000 : 10000);
  }
}

/* ==========================================================================
   Navigation & Sidebar
   ========================================================================== */

function switchView(viewName) {
  if (!VIEW_TITLES[viewName]) return;
  activeView = viewName;
  window.location.hash = `#/${viewName}`;

  document.querySelectorAll(".nav-item").forEach((btn) => {
    if (btn.dataset.view === viewName) btn.classList.add("is-active");
    else btn.classList.remove("is-active");
  });

  document.querySelectorAll(".view-pane").forEach((pane) => {
    if (pane.id === `pane-${viewName}`) pane.classList.add("is-active");
    else pane.classList.remove("is-active");
  });

  const pageTitle = $("#page-title");
  if (pageTitle) pageTitle.textContent = VIEW_TITLES[viewName];

  if (viewName === "site-manage") {
    initNewSiteTagsPicker();
  }
  if (viewName === "batch-config") {
    loadBatchConfig();
  }

  closeEvidenceDrawer();
  closeSiteDrawer();
}

document.querySelectorAll("[data-view]").forEach((btn) => {
  btn.addEventListener("click", () => switchView(btn.dataset.view));
});

$("#sidebar-toggle-btn")?.addEventListener("click", () => {
  $("#app-sidebar")?.classList.toggle("is-collapsed");
});

$("#jump-to-tasks-btn")?.addEventListener("click", () => switchView("tasks"));
$("#jump-to-trend-btn")?.addEventListener("click", () => switchView("history"));
$("#jump-to-history-btn")?.addEventListener("click", () => switchView("history"));
$("#overview-jump-health-btn")?.addEventListener("click", () => switchView("health"));
$("#jump-to-ai-config-btn")?.addEventListener("click", () => switchView("batch-config"));

/* ==========================================================================
   Site Details Slide-over Drawer (右侧浮层详情页)
   ========================================================================== */

function openSiteDetailDrawer(siteName) {
  const task = (state.tasks || []).find((t) => t.name === siteName);
  if (!task) return;

  const cred = (state.credentials || []).find((c) => c.site === siteName);
  const isDone = isDoneTask(task);
  const isFail = isFailedTask(task);
  const isSupp = isSuppressedTask(task);
  const pillClass = isSupp ? "is-suppressed" : isDone ? "is-ok" : isFail ? "is-fail" : "is-pending";
  const pillText = isSupp ? "熔断" : isDone ? "已打卡" : isFail ? "失败" : "待办";
  const category = categorizeSite(task);

  // Find recent run executions for this specific site
  const siteHistory = [];
  (state.runs || []).forEach((run) => {
    (run.items || []).forEach((item, itemIdx) => {
      const matchName = item.site_name || item.site;
      if (matchName === siteName) {
        siteHistory.push({
          run_id: run.id,
          run_day: run.day,
          started_at: run.started_at,
          ...item,
          uid: `${run.id}-${itemIdx}`,
        });
      }
    });
  });

  // Header Elements
  const avatarBox = $("#site-drawer-avatar");
  if (avatarBox) avatarBox.innerHTML = getServiceSvgIcon(task.name, task.provider);
  const titleEl = $("#site-drawer-title");
  if (titleEl) titleEl.textContent = task.name;
  const catEl = $("#site-drawer-category");
  if (catEl) catEl.textContent = category;
  const statusPill = $("#site-drawer-status-pill");
  if (statusPill) {
    statusPill.className = `tile-status-pill ${pillClass}`;
    $("#site-drawer-status-text").textContent = pillText;
  }
  const safeUrl = (task.url && (task.url.startsWith("http://") || task.url.startsWith("https://"))) ? task.url : null;
  const urlEl = $("#site-drawer-url");
  if (urlEl) urlEl.textContent = safeUrl || "无直接 URL";

  // 1. Config Pane
  const paneConfig = $("#site-pane-config");
  if (paneConfig) {
    const isManualMode = isManualTask(task);
    paneConfig.innerHTML = `
      <div class="tile-info-grid tile-info-col1 mb-md">
        <div>
          <div class="tile-prop-label">站点名称 (NAME)</div>
          <div class="tile-prop-val text-lg"><strong>${esc(task.name)}</strong></div>
        </div>
        <div>
          <div class="tile-prop-label">签到模式与隔离策略 (CHECK-IN MODE)</div>
          <div class="tile-prop-val">
            <span class="tile-category-tag ${isManualMode ? "manual" : ""}">${isManualMode ? `${uiIcon("user-check", { size: 12 })} 手工签到 (每日定时批次自动跳过)` : `${uiIcon("zap", { size: 12 })} 自动签到 (08:10 自动化中枢执行)`}</span>
          </div>
        </div>
        <div>
          <div class="tile-prop-label">分类 (CATEGORY)</div>
          <div class="tile-prop-val"><span class="tile-category-tag">${esc(category)}</span></div>
        </div>
        <div>
          <div class="tile-prop-label">自动化引擎 (PROVIDER)</div>
          <div class="tile-prop-val font-mono"><code>${esc(task.provider || "auto")}</code></div>
        </div>
        <div>
          <div class="tile-prop-label">数据库关联路径</div>
          <div class="tile-prop-val font-mono">${esc(task.obsidian_path || `system.db (Site ID: ${task.site_id || "-"})`)}</div>
        </div>
        <div>
          <div class="tile-prop-label">签到收益与账户余额 (REWARD & BALANCE)</div>
          <div class="tile-prop-val">
            ${(isDone && (task.task_reward_text || task.last_reward_text)) ? `<span class="tile-reward-badge lg">${uiIcon("gift", { size: 13 })} <strong>${esc(task.task_reward_text || task.last_reward_text)}</strong></span> ` : ""}
            ${task.last_balance_text ? `<span class="tile-balance-badge lg">${uiIcon("coin", { size: 13 })} <strong>${esc(task.last_balance_text)}</strong></span> <span class="tile-prop-label text-xs">(${esc(task.balance_updated_at || '未记录时间')})</span>` : (!(isDone && (task.task_reward_text || task.last_reward_text)) ? `<span class="tile-prop-label">尚未采集余额</span>` : "")}
          </div>
        </div>
        <div>
          <div class="tile-prop-label">任务来源 (SOURCE)</div>
          <div class="tile-prop-val">${esc(task.source || "system")}</div>
        </div>
      </div>

      <!-- Config & Mode Editor Form -->
      <div class="content-card">
        <div class="card-title mb-sm">${uiIcon("settings", { size: 15 })} 修改站点执行属性与签到链路</div>
        <form id="site-drawer-config-form">
          <input type="hidden" name="name" value="${esc(task.name)}">
          <div class="form-group-item">
            <label for="site-drawer-checkin-mode">签到模式 (Execution Mode)</label>
            <select name="checkin_mode" id="site-drawer-checkin-mode">
              <option value="auto" ${!isManualMode ? "selected" : ""}>自动签到 (每日 08:10 批次有头 CDP 附着执行)</option>
              <option value="manual" ${isManualMode ? "selected" : ""}>手动签到 (专属人工签到池 · 每日批次自动跳过)</option>
            </select>
            <small class="tile-prop-label mt-xs d-block">
              提示：含有复杂人机验证码 (Turnstile/Geetest)、2FA 或独立风控检测的站点请切换为「手动签到」。
            </small>
          </div>
          <div class="form-group-item">
            <label>标签 (Tags，多选已存在或新增)</label>
            <div class="tags-picker-group">
              <div class="tags-chips-cloud" id="drawer-site-tags-checkboxes"></div>
              <div class="tags-custom-add-row">
                <input id="drawer-site-custom-tag-input" placeholder="输入自定义新标签...">
                <button type="button" class="btn sm" id="drawer-site-add-tag-btn">${uiIcon("plus", { size: 12 })} 添加标签</button>
              </div>
            </div>
            <input type="hidden" name="tags" id="site-drawer-tags" value="${esc(task.tags || "")}">
          </div>
          <div class="form-group-item">
            <label for="site-drawer-url">入口网址 (Target URL)</label>
            <input type="text" name="url" id="site-drawer-url-input" value="${esc(task.url || "")}" placeholder="https://...">
          </div>
          <button type="submit" class="btn primary sm" id="site-drawer-save-config-btn">${uiIcon("check", { size: 13 })} 保存站点配置</button>
        </form>
      </div>

      <!-- Danger Zone Card -->
      <div class="content-card danger-zone-card mt-lg">
        <div class="card-title text-danger">${uiIcon("alert-triangle", { size: 15 })} 危险区域 (Danger Zone)</div>
        <p class="tile-prop-label text-xs mt-xs">
          彻底删除此站点及其在今日待办任务、Keychain 凭据箱与健康熔断库中的所有关联记录。历史批次证据将保留站点名称以供审计。
        </p>
        <div class="action-bar-row mt-sm">
          <button type="button" class="btn danger sm" id="site-drawer-delete-site-btn">${uiIcon("trash", { size: 13 })} 删除该签到站</button>
        </div>
      </div>
    `;

    const drawerTagsPicker = initTagsPicker(
      "#drawer-site-tags-checkboxes",
      "#site-drawer-tags",
      "#drawer-site-custom-tag-input",
      "#drawer-site-add-tag-btn",
      task.tags || ""
    );

    $("#site-drawer-checkin-mode")?.addEventListener("change", (e) => {
      if (e.target.value === "auto") {
        drawerTagsPicker?.removeTag("manual");
      }
    });

    $("#site-drawer-delete-site-btn")?.addEventListener("click", async () => {
      const confirmText = `确定彻底删除站点「${task.name}」吗？\n\n此操作将同时清理：\n1. 今日签到待办任务\n2. 绑定的 Keychain 凭据密钥（如有）\n3. 健康状态与熔断抑制记录\n\n操作不可逆，是否继续？`;
      const confirmed = await showConfirm({
        title: "删除站点确认",
        message: confirmText,
        confirmText: "确认删除",
        cancelText: "取消",
        danger: true,
        icon: "alert-triangle",
      });
      if (!confirmed) return;

      const delBtn = $("#site-drawer-delete-site-btn");
      const origHtml = delBtn ? delBtn.innerHTML : "";
      if (delBtn) {
        delBtn.disabled = true;
        delBtn.innerHTML = `${uiIcon("loader", { size: 13, class: "spin" })} 正在删除...`;
      }
      try {
        const res = await api("/api/sites/delete", { name: task.name });
        if (res.queued && res.mode === "remote") {
          // Dispatch mode: the node that owns the authoritative DB performs
          // the cascade delete (tasks + keychain + obsidian) and syncs back.
          // Interaction mirrors manual completion: the card disappears the
          // moment the command is accepted (optimistic delete overlay), then
          // job done + replica echo confirm it. Job failure reverts the card.
          optimisticDeleteTask(task.name);
          closeSiteDrawer();
          showToast(`已发布删除指令至节点 ${res.node || "mac"}（作业 #${res.job_id}），正在等待执行回显...`, "info");
          try {
            await load();
            const settled = await trackDispatchJob(res.job_id, 20000);
            if (settled && settled.status === "done") {
              // Job done ≠ card gone: the node still has to scp-sync the
              // replica back. The optimistic overlay already hides the card,
              // so wait for the replica echo (or a grace window) before
              // reporting success and clearing the overlay for good.
              const gone = await waitForSiteGone(task.name, 45000);
              if (gone) {
                showToast(`站点「${task.name}」已从节点 ${res.node || "mac"} 彻底删除`, "success");
              } else {
                showToast(`节点已删除「${task.name}」，副本同步稍后自动完成。`, "info");
              }
            } else if (settled) {
              clearOptimisticDelete(task.name);
              showToast(`节点删除失败（作业 #${res.job_id}）：${settled.message || settled.status}`, "error");
              await load();
            } else {
              showToast(`作业 #${res.job_id} 仍在执行，站点即将消失于列表。`, "info");
            }
          } finally {
            // Terminal or timed out: let the authoritative replica state show.
            clearOptimisticDelete(task.name);
          }
          await load();
          return;
        }
        if (res.propagated === false) {
          showToast(`看板已删除，但同步到执行节点失败——下次 DB 同步可能复活该站点，请联系维护者。`, "error");
        }
        showToast(`站点「${task.name}」已成功删除`, "success");
        closeSiteDrawer();
        await load();
      } catch (err) {
        showToast(`删除站点失败: ${err.message}`, "error");
        if (delBtn) {
          delBtn.disabled = false;
          delBtn.innerHTML = origHtml;
        }
      }
    });

    $("#site-drawer-config-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const btn = e.target.querySelector('button[type="submit"]');
      const origHtml = btn ? btn.innerHTML : "";
      if (btn) {
        btn.disabled = true;
        btn.innerHTML = `<ui-icon name="loader" size="13" class="spin"></ui-icon> 正在保存...`;
      }
      try {
        const formData = new FormData(e.target);
        const formObj = Object.fromEntries(formData);
        if (formObj.checkin_mode === "auto") {
          const cleanTags = (formObj.tags || "")
            .split(",")
            .map((s) => s.trim())
            .filter((s) => s && s.toLowerCase() !== "manual")
            .join(",");
          formObj.tags = cleanTags;
        }
        const targetSiteName = formObj.name || task.name;
        const res = await api("/api/sites/update", formObj);
        if (res.queued && res.mode === "remote") {
          showToast(`已发布配置更新指令至节点 ${res.node || "mac"}（作业 #${res.job_id}），正在等待执行...`, "info");
          await load();
          const settled = await trackDispatchJob(res.job_id, 20000);
          if (settled && settled.status === "done") {
            showToast(`站点「${targetSiteName}」配置已在节点生效`, "success");
          } else if (settled) {
            showToast(`节点更新配置失败（作业 #${res.job_id}）：${settled.message || settled.status}`, "error");
          } else {
            showToast(`作业 #${res.job_id} 仍在执行，配置稍后生效。`, "info");
          }
        } else {
          showToast(`站点「${targetSiteName}」配置已更新为 ${formObj.checkin_mode === "manual" ? "手动签到" : "自动签到"}`, "success");
        }
        await load();
        openSiteDetailDrawer(targetSiteName);
      } catch (err) {
        showToast(`更新配置失败: ${err.message}`, "error");
      } finally {
        if (btn) {
          btn.disabled = false;
          btn.innerHTML = origHtml;
        }
      }
    });
  }

  // 2. Credentials Pane
  const paneCreds = $("#site-pane-credentials");
  if (paneCreds) {
    paneCreds.innerHTML = cred ? `
      <div class="tile-info-grid tile-info-col1 mb-md">
        <div>
          <div class="tile-prop-label">KEYCHAIN 引用标识 (REF)</div>
          <div class="tile-prop-val font-mono"><code>${esc(cred.ref)}</code></div>
        </div>
        <div>
          <div class="tile-prop-label">凭据类型 (KIND)</div>
          <div class="tile-prop-val"><span class="tile-status-pill is-pending"><span class="tile-pulse-dot"></span>${esc(cred.kind)}</span></div>
        </div>
        <div>
          <div class="tile-prop-label">备注标签 (LABEL)</div>
          <div class="tile-prop-val">${esc(cred.label || "默认主账号")}</div>
        </div>
        <div>
          <div class="tile-prop-label">最后更新时间 (UPDATED)</div>
          <div class="tile-prop-val">${esc(cred.updated_at || "-")}</div>
        </div>
      </div>
      <button class="btn danger sm" id="site-drawer-delete-cred-btn">${uiIcon("trash", { size: 13 })} 删除该凭据</button>
    ` : `
      <div class="empty-cell mb-md">未绑定 Keychain 独立凭据（使用浏览器 Profile 登录态或免密签到）</div>
      <div class="content-card">
        <div class="card-title mb-sm">${uiIcon("key", { size: 15 })} 绑定新凭据到 macOS Keychain</div>
        <form id="site-drawer-cred-form">
          <input type="hidden" name="site" value="${esc(task.name)}">
          <div class="form-group-item">
            <label for="site-drawer-cred-kind">凭据类型</label>
            <select name="kind" id="site-drawer-cred-kind">
              <option value="token">API Token / Bearer</option>
              <option value="cookie">Cookie 字符串</option>
              <option value="password">账号密码组合 (Password)</option>
            </select>
          </div>
          <div class="form-group-item is-hidden" id="site-drawer-cred-account-row">
            <label for="site-drawer-cred-account">登录账号 / 用户名 / 邮箱 *</label>
            <input type="text" name="account" id="site-drawer-cred-account" placeholder="输入站点登录账号/用户名/邮箱...">
          </div>
          <div class="form-group-item">
            <label for="site-drawer-cred-secret" id="site-drawer-cred-secret-label">API Token / Bearer 令牌 * (保存在系统 Keychain)</label>
            <input type="password" name="secret" id="site-drawer-cred-secret" placeholder="输入 API Token / 密钥..." required>
          </div>
          <div class="form-group-item">
            <label for="site-drawer-cred-label">备注标签 (可选)</label>
            <input type="text" name="label" id="site-drawer-cred-label" placeholder="如: 主账号 / session_id">
          </div>
          <button type="submit" class="btn primary sm block">保存并绑定凭据</button>
        </form>
      </div>
    `;

    const kindSelect = $("#site-drawer-cred-kind");
    const accountRow = $("#site-drawer-cred-account-row");
    const accountInput = $("#site-drawer-cred-account");
    const secretLabel = $("#site-drawer-cred-secret-label");
    const secretInput = $("#site-drawer-cred-secret");

    const updateCredKindUi = () => {
      if (!kindSelect) return;
      applyCredentialKindRules({
        kind: kindSelect.value,
        accountRow,
        accountInput,
        secretLabel,
        secretInput,
        storageDesc: "保存在系统 Keychain",
      });
    };
    if (kindSelect) {
      kindSelect.addEventListener("change", updateCredKindUi);
      updateCredKindUi();
    }

    $("#site-drawer-delete-cred-btn")?.addEventListener("click", async () => {
      const confirmed = await showConfirm({
        title: "删除凭据确认",
        message: `确定删除站点「${task.name}」的 Keychain 凭据吗？\n\n删除后该站点将失去凭据信息。`,
        confirmText: "确认删除",
        cancelText: "取消",
        danger: true,
        icon: "alert-triangle",
      });
      if (!confirmed) return;
      try {
        const delRes = await api("/api/credentials/delete", { ref: cred.ref });
        await load();
        openSiteDetailDrawer(siteName);
        if (delRes.queued && delRes.mode === "remote") {
          showToast(`已发布凭据删除指令至节点 ${delRes.node || "mac"}（作业 #${delRes.job_id}）...`, "info");
          const settled = await trackDispatchJob(delRes.job_id, 20000);
          if (settled && settled.status === "done") {
            showToast("凭据已从节点 Keychain 删除", "success");
          } else if (settled) {
            showToast(`节点删除凭据失败（作业 #${delRes.job_id}）：${settled.message || settled.status}`, "error");
          } else {
            showToast(`作业 #${delRes.job_id} 仍在执行。`, "info");
          }
        } else {
          showToast("凭据已安全删除", "success");
        }
      } catch (err) { showToast(err.message, "error"); }
    });

    $("#site-drawer-cred-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const formData = new FormData(e.target);
        const formObj = Object.fromEntries(formData);
        if (formObj.kind === "password") {
          const account = (formObj.account || "").trim();
          const secret = (formObj.secret || "").trim();
          if (!account) {
            showToast("请输入账号/用户名");
            return;
          }
          formObj.secret = JSON.stringify({ account, password: secret });
          if (!formObj.label) formObj.label = account;
        }
        delete formObj.account;
        const credRes = await api("/api/credentials", formObj);
        await load();
        openSiteDetailDrawer(siteName);
        if (credRes.queued && credRes.mode === "remote") {
          showToast(`已发布凭据保存指令至节点 ${credRes.node || "mac"}（作业 #${credRes.job_id}），正在等待执行...`, "info");
          const settled = await trackDispatchJob(credRes.job_id, 20000);
          if (settled && settled.status === "done") {
            showToast("凭据已保存到节点 Keychain", "success");
          } else if (settled) {
            showToast(`节点保存凭据失败（作业 #${credRes.job_id}）：${settled.message || settled.status}`, "error");
          } else {
            showToast(`作业 #${credRes.job_id} 仍在执行，凭据稍后生效。`, "info");
          }
        } else {
          showToast("凭据已安全保存到 Keychain");
        }
      } catch (err) { showToast(err.message); }
    });
  }

  // 2.5 Balance & Ledger Pane (RFC-043 资产快照、历史明细与手动调整)
  const paneBalance = $("#site-pane-balance");
  if (paneBalance) {
    const hasBalance = task.last_balance != null || (task.last_balance_text && task.last_balance_text.trim() !== "");
    const currentBalanceText = task.last_balance_text || (task.last_balance != null ? `$${Number(task.last_balance).toFixed(2)}` : "");
    paneBalance.innerHTML = `
      <div class="tile-info-grid tile-info-col1 mb-md">
        <div>
          <div class="tile-prop-label">当前账户余额快照 (CURRENT BALANCE)</div>
          <div class="tile-prop-val">
            ${hasBalance ? `
              <span class="tile-balance-badge lg">${uiIcon("coin", { size: 14 })} <strong>${esc(currentBalanceText)}</strong></span>
              <span class="tile-prop-label text-xs ml-xs">(${esc(task.balance_updated_at || '最近更新')})</span>
            ` : `
              <span class="tile-prop-label">尚未采集或录入该站点余额数据</span>
            `}
          </div>
        </div>
        <div>
          <div class="tile-prop-label">数值额度解析 (PARSED AMOUNT)</div>
          <div class="tile-prop-val font-mono">${task.last_balance != null ? Number(task.last_balance).toFixed(4) : "-"}</div>
        </div>
      </div>

      <!-- Manual Balance Adjustment Form -->
      <div class="content-card mb-md">
        <div class="card-title mb-sm">${uiIcon("edit", { size: 15 })} 手动调整与录入账户资产 (Manual Adjustment)</div>
        <form id="site-drawer-balance-form">
          <input type="hidden" name="name" value="${esc(task.name)}">
          <div class="form-group-item">
            <label for="site-balance-amount">资产金额 / 积分数值 *</label>
            <input type="number" step="any" id="site-balance-amount" name="amount" placeholder="例如: 15.50 或 500" value="${task.last_balance != null ? Number(task.last_balance) : ""}" required>
          </div>
          <div class="form-group-item">
            <label for="site-balance-currency">计费币种 / 单位</label>
            <select id="site-balance-currency" name="currency">
              <option value="USD">USD ($ 美元 · New API / One API 标准)</option>
              <option value="CNY">CNY (¥ 人民币 · 国内平台)</option>
              <option value="POINTS">POINTS (积分 / 算力点 · GLaDOS 等)</option>
              <option value="OTHER">其他币种 / 自定义</option>
            </select>
          </div>
          <div class="form-group-item">
            <label for="site-balance-raw-text">自定义展示文案 (可选，留空则按币种自动生成)</label>
            <input type="text" id="site-balance-raw-text" name="raw_text" placeholder="例如: $15.50 / 500 积分 (剩 30 天)" value="${esc(task.last_balance_text || "")}">
          </div>
          <div class="form-group-item">
            <label for="site-balance-day">归属记录日期 (可选，留空默认今日)</label>
            <input type="text" id="site-balance-day" name="day" placeholder="例如: 2026-10-10">
          </div>
          <button type="submit" class="btn primary sm block">${uiIcon("coin", { size: 13 })} 保存资产调整记录</button>
        </form>
      </div>

      <!-- Balance History Records Table -->
      <div class="content-card">
        <div class="card-title mb-sm">${uiIcon("history", { size: 15 })} 资产变动时序流水账本 (Ledger History)</div>
        <div id="site-drawer-balance-history-wrap">
          <div class="empty-cell">正在读取该站点资产历史记录...</div>
        </div>
      </div>
    `;

    // Default currency for selector
    const curSelect = $("#site-balance-currency");
    if (curSelect) {
      if (task.last_balance_currency) {
        curSelect.value = task.last_balance_currency;
      } else if (task.last_balance_text) {
        const lower = task.last_balance_text.toLowerCase();
        if (lower.includes("¥") || lower.includes("cny") || lower.includes("元")) {
          curSelect.value = "CNY";
        } else if (lower.includes("积分") || lower.includes("point") || lower.includes("点")) {
          curSelect.value = "POINTS";
        } else if (lower.includes("$") || lower.includes("usd")) {
          curSelect.value = "USD";
        }
      }
    }

    // Bind manual update form submit
    $("#site-drawer-balance-form")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const formData = new FormData(e.target);
        const formObj = Object.fromEntries(formData);
        const res = await api("/api/sites/balance", formObj);
        if (res.queued && res.mode === "remote") {
          showToast(`已发布资产更新指令至节点 ${res.node || "mac"}（作业 #${res.job_id}），正在等待执行...`, "info");
          const settled = await trackDispatchJob(res.job_id, 20000);
          if (settled && settled.status === "done") {
            showToast(`站点「${task.name}」资产已在节点更新`, "success");
          } else if (settled) {
            showToast(`节点更新资产失败（作业 #${res.job_id}）：${settled.message || settled.status}`, "error");
          } else {
            showToast(`作业 #${res.job_id} 仍在执行。`, "info");
          }
        } else {
          showToast(`站点「${task.name}」资产已更新为 ${res.balance?.raw_text || formObj.amount}`, "success");
        }
        await load();
        openSiteDetailDrawer(siteName);
        switchSiteDrawerTab("balance");
      } catch (err) {
        showToast(`更新资产失败: ${err.message}`, "error");
      }
    });

    // Fetch balance history records with race-condition guard
    const historyWrapInit = $("#site-drawer-balance-history-wrap");
    if (historyWrapInit) {
      historyWrapInit.dataset.currentSite = siteName;
    }
    api(`/api/sites/balance/history?site=${encodeURIComponent(siteName)}`, null, "GET")
      .then((res) => {
        const historyWrap = $("#site-drawer-balance-history-wrap");
        if (!historyWrap || historyWrap.dataset.currentSite !== siteName) return;
        const list = (res && res.history) || [];
        if (!list.length) {
          historyWrap.innerHTML = `<div class="empty-cell">暂无该站点的资产变动记录</div>`;
          return;
        }
        historyWrap.innerHTML = `
          <div class="table-responsive balance-history-table-wrap">
            <table class="modern-table">
              <thead>
                <tr>
                  <th>日期</th>
                  <th>变动快照</th>
                  <th>本次签到收益</th>
                  <th>解析数值</th>
                  <th>币种</th>
                  <th>记录来源</th>
                  <th>记录时间</th>
                </tr>
              </thead>
              <tbody>
                ${list.map((h) => {
                  const src = (h.source || "api").toLowerCase();
                  const srcBadgeClass = src === "manual" ? "manual" : src === "dom" ? "dom" : "api";
                  const srcText = src === "manual" ? "手动调整" : src === "dom" ? "页面解析" : "接口采集";
                  return `
                    <tr>
                      <td><strong>${esc(h.day || "-")}</strong></td>
                      <td><span class="tile-balance-badge">${esc(h.raw_text || "-")}</span></td>
                      <td>${h.reward_text ? `<span class="tile-reward-badge">${uiIcon("gift", { size: 11 })} ${esc(h.reward_text)}</span>` : `<span class="tile-prop-label">-</span>`}</td>
                      <td class="font-mono">${h.amount != null ? Number(h.amount).toFixed(2) : "-"}</td>
                      <td><code>${esc(h.currency || "USD")}</code></td>
                      <td><span class="balance-history-badge ${srcBadgeClass}">${srcText}</span></td>
                      <td class="text-xs text-muted font-mono">${esc(h.created_at || "-")}</td>
                    </tr>
                  `;
                }).join("")}
              </tbody>
            </table>
          </div>
        `;
      })
      .catch((err) => {
        const historyWrap = $("#site-drawer-balance-history-wrap");
        if (historyWrap && historyWrap.dataset.currentSite === siteName) {
          historyWrap.innerHTML = `<div class="empty-cell text-danger">读取资产历史记录失败: ${esc(err.message)}</div>`;
        }
      });
  }

  // 3. Health & Diagnostics Pane
  const paneHealth = $("#site-pane-health");
  if (paneHealth) {
    paneHealth.innerHTML = `
      <div class="tile-info-grid tile-info-col1 mb-md">
        <div>
          <div class="tile-prop-label">今日签到状态</div>
          <div class="tile-prop-val">
            <span class="tile-status-pill ${pillClass}">
              <span class="tile-pulse-dot"></span>
              ${pillText}
            </span>
          </div>
        </div>
        <div>
          <div class="tile-prop-label">熔断健康状态 (CIRCUIT BREAKER)</div>
          <div class="tile-prop-val">${isSupp ? `<span class="text-danger font-bold">${uiIcon("shield-alert", { size: 14, className: "text-danger" })} 确定性连续失败已熔断抑制</span>` : `<span class="text-success">${uiIcon("shield-check", { size: 14, className: "text-success" })} 健康良好 (Active)</span>`}</div>
        </div>
        <div>
          <div class="tile-prop-label">连续失败计数 (FAILURES)</div>
          <div class="tile-prop-val font-mono">${task.site_health_failures || 0} 次</div>
        </div>
        <div>
          <div class="tile-prop-label">最新执行/失败原因归因</div>
          <div class="tile-prop-val font-mono">${task.last_reason ? `<code>${esc(task.last_reason)}</code>` : `<span class="text-muted">无异常记录</span>`}</div>
        </div>
      </div>
      ${task.last_reason && !isDone ? `
        <div class="tile-reason-alert mb-md">
          <strong>诊断分析：</strong>${task.last_reason.includes("dead_url") ? "站点域名可能已失效或被 DNS 污染，请检查站点最新可达网址。" : task.last_reason.includes("cloudflare") ? "触发 Cloudflare 强质询验证盾，需在 Chrome 9222 实例中手动完成一次人机验证。" : task.last_reason.includes("auth") ? "登录态已过期，请在签到 Profile 中重新登录该站点。" : "站点可能改版或签到按钮选择器有变动。"}
        </div>
      ` : task.last_reason === "manual_confirmed" ? `
        <div class="tile-reason-alert is-success mb-md">
          ${uiIcon("check-circle", { size: 14, className: "text-success" })} <strong>人工打卡确认：</strong>今日已由用户手动完成签到并成功标记。
        </div>
      ` : ""}
    `;
  }

  // 4. History Logs Pane
  const paneHistory = $("#site-pane-history");
  if (paneHistory) {
    paneHistory.innerHTML = siteHistory.length ? `
      <div class="table-responsive">
        <table class="modern-table">
          <thead>
            <tr>
              <th>批次 ID</th>
              <th>日期</th>
              <th>状态</th>
              <th>耗时</th>
              <th>原因归因</th>
              <th>证据</th>
            </tr>
          </thead>
          <tbody>
            ${siteHistory.map((h) => `
              <tr>
                <td><strong>#${h.run_id}</strong></td>
                <td>${esc(h.run_day || "-")}</td>
                <td>
                  <span class="tile-status-pill ${h.status === "OK" || h.status === "ALREADY" ? "is-ok" : "is-fail"}">
                    <span class="tile-pulse-dot"></span>
                    ${esc(h.status)}
                  </span>
                </td>
                <td>${h.latency_ms ? `${(h.latency_ms / 1000).toFixed(1)}s` : h.duration_ms ? `${(h.duration_ms / 1000).toFixed(1)}s` : "-"}</td>
                <td><code>${esc(h.reason || "-")}</code></td>
                <td><button class="btn sm" data-view-site-evidence="${esc(h.uid)}">查看证据 ${uiIcon("arrow-right", { size: 12 })}</button></td>
              </tr>
            `).join("")}
          </tbody>
        </table>
      </div>
    ` : `<div class="empty-cell">暂无该站点的单独执行流水记录</div>`;

    paneHistory.querySelectorAll("[data-view-site-evidence]").forEach((btn) => {
      btn.onclick = () => {
        const uid = btn.dataset.viewSiteEvidence;
        const item = siteHistory.find((h) => h.uid === uid);
        if (item) {
          openEvidenceDrawer(`批次 #${item.run_id} · ${siteName}`, `执行状态: ${item.status} · 耗时: ${item.latency_ms || item.duration_ms || 0}ms`, item);
        }
      };
    });
  }

  // Footer Actions
  const footerBar = $("#site-drawer-footer");
  if (footerBar) {
    footerBar.innerHTML = `
      <div class="action-bar-row">
        <button class="btn primary" id="site-drawer-run-btn">${uiIcon("play", { size: 13 })} 自动化执行</button>
        ${safeUrl ? `<button class="btn" id="site-drawer-manual-checkin-btn">${uiIcon("globe", { size: 13 })} 手动签到 (打开网页) ${uiIcon("external-link", { size: 12 })}</button>` : ""}
        <button class="btn success" id="site-drawer-mark-complete-btn">${isDone ? uiIcon("undo", { size: 13 }) + " 取消打卡 (恢复未完成)" : uiIcon("check", { size: 13 }) + " 标记为已完成"}</button>
      </div>
    `;
    $("#site-drawer-run-btn")?.addEventListener("click", (e) => {
      triggerRun([task.name], e.currentTarget);
      showToast(`已触发站点 ${task.name} 的自动化签到作业`);
    });
    $("#site-drawer-manual-checkin-btn")?.addEventListener("click", () => {
      handleManualCheckin(task.name, safeUrl);
    });
    $("#site-drawer-mark-complete-btn")?.addEventListener("click", (e) => {
      markTaskManuallyComplete(task.name, e.currentTarget);
    });
  }

  switchSiteDrawerTab("config");
  closeEvidenceDrawer();
  const drawer = $("#site-drawer-panel");
  const backdrop = $("#drawer-backdrop");
  if (backdrop) backdrop.classList.add("is-visible");
  if (drawer) drawer.classList.add("is-open");
}

function switchSiteDrawerTab(tabKey) {
  document.querySelectorAll("#site-drawer-panel [data-site-tab]").forEach((btn) => {
    if (btn.dataset.siteTab === tabKey) btn.classList.add("is-active");
    else btn.classList.remove("is-active");
  });
  document.querySelectorAll("#site-drawer-panel .drawer-tab-pane").forEach((pane) => {
    if (pane.id === `site-pane-${tabKey}`) pane.classList.add("is-active");
    else pane.classList.remove("is-active");
  });
}

document.querySelectorAll("#site-drawer-panel [data-site-tab]").forEach((btn) => {
  btn.addEventListener("click", () => switchSiteDrawerTab(btn.dataset.siteTab));
});

function closeSiteDrawer() {
  const drawer = $("#site-drawer-panel");
  const backdrop = $("#drawer-backdrop");
  if (drawer) drawer.classList.remove("is-open");
  if (backdrop && !$("#drawer-panel")?.classList.contains("is-open")) {
    backdrop.classList.remove("is-visible");
  }
}

$("#site-drawer-close-btn")?.addEventListener("click", closeSiteDrawer);

/* ==========================================================================
   4-Tab Evidence Drawer (KnowledgeDrawer Engine)
   ========================================================================== */

function openEvidenceDrawer(title, subtitle, item) {
  const drawer = $("#drawer-panel");
  const backdrop = $("#drawer-backdrop");
  if (!drawer || !backdrop) return;

  $("#drawer-title").textContent = title || "执行证据详情";
  $("#drawer-subtitle").textContent = subtitle || "CDP 自动化执行上下文与验证快照";

  let parsedEvidence = null;
  if (item && item.evidence_json) {
    try { parsedEvidence = typeof item.evidence_json === "string" ? JSON.parse(item.evidence_json) : item.evidence_json; }
    catch { parsedEvidence = null; }
  }

  // 1. Tab Actions Pane
  const paneActions = $("#pane-tab-actions");
  if (paneActions) {
    const trace = (parsedEvidence && parsedEvidence.trace) || [];
    paneActions.innerHTML = trace.length ? `
      <div class="trace-steps-wrap">
        ${trace.map((step, idx) => {
          const status = step.status || (step.error ? "error" : "success");
          return `
            <div class="step-card">
              <div class="step-num ${esc(status)}">${status === "success" ? uiIcon("check", { size: 13 }) : status === "error" ? uiIcon("circle-x", { size: 13 }) : uiIcon("loader", { size: 13 })}</div>
              <div class="step-body">
                <div class="step-title">${esc(step.name || step.action || `Step ${idx + 1}`)}</div>
                ${step.detail ? `<p class="tile-prop-label">${esc(step.detail)}</p>` : ""}
                ${step.duration_ms ? `<span class="tile-category-tag">${step.duration_ms}ms</span>` : ""}
              </div>
            </div>
          `;
        }).join("")}
      </div>
    ` : `
      <div class="empty-cell">未记录动作流水跟踪或由底层原生 Runner 快速完成</div>
    `;
  }

  // 2. Tab Confirmation Assertions Pane
  const paneConfirmation = $("#pane-tab-confirmation");
  if (paneConfirmation) {
    const confObj = parsedEvidence && (parsedEvidence.confirmation || parsedEvidence.post || parsedEvidence.attribution);
    paneConfirmation.innerHTML = `
      <div class="drawer-head-box">
        <div>
          <strong class="drawer-title-main">打卡状态判定 (Confirmation Assertions)</strong>
          <div class="drawer-subtitle-sub">双重校验与 DOM 文本匹对结果</div>
        </div>
        <span class="tile-status-pill ${item.status === "OK" || item.status === "ALREADY" ? "is-ok" : "is-fail"}">
          <span class="tile-pulse-dot"></span>
          ${esc(item.status)}
        </span>
      </div>

      ${item.reason ? `
        <div>
          <label class="drawer-section-label error">异常 / 失败原因</label>
          <pre class="evidence-box-viewer error font-mono">${esc(item.reason)}</pre>
        </div>
      ` : `
        <div class="step-card">
          <div class="step-num success">${uiIcon("check", { size: 14 })}</div>
          <div class="step-body">
            <div class="step-title">签到断言成功</div>
            <p class="tile-prop-label">页面返回成功判定文本，任务标记为已完成。</p>
          </div>
        </div>
      `}

      ${confObj ? `
        <div>
          <label class="drawer-section-label">确认依据负载 (Confirmation Data)</label>
          <pre class="evidence-box-viewer font-mono">${esc(JSON.stringify(confObj, null, 2))}</pre>
        </div>
      ` : ""}
    `;
  }

  // 3. Tab Attribution Pane
  const paneAttribution = $("#pane-tab-attribution");
  if (paneAttribution) {
    paneAttribution.innerHTML = `
      <div class="drawer-kpi-grid">
        <div class="kpi-card">
          <div>
            <div class="kpi-info-label">总执行耗时</div>
            <div class="kpi-info-val">${item.latency_ms || 0} ms</div>
          </div>
        </div>
        <div class="kpi-card">
          <div>
            <div class="kpi-info-label">状态归因</div>
            <div class="kpi-info-val val-md">${esc(parsedEvidence?.attribution || item.provider || "runner")}</div>
          </div>
        </div>
      </div>
      <div>
        <label class="drawer-section-label">执行环境参数</label>
        <div class="tile-info-grid tile-info-col1">
          <div>
            <div class="tile-prop-label">执行引擎 (Provider)</div>
            <div class="tile-prop-val">${esc(item.provider || "auto")}</div>
          </div>
          <div>
            <div class="tile-prop-label">调度阶段 (Stage)</div>
            <div class="tile-prop-val">${esc(item.stage || "-")}</div>
          </div>
          <div>
            <div class="tile-prop-label">记录创建时间</div>
            <div class="tile-prop-val">${esc(item.created_at || "-")}</div>
          </div>
        </div>
      </div>
    `;
  }

  // 4. Tab JSON Pane
  const paneJson = $("#pane-tab-json");
  if (paneJson) {
    const rawJson = item.evidence_json || "{}";
    let formattedJson = rawJson;
    try { formattedJson = JSON.stringify(JSON.parse(rawJson), null, 2); } catch {}
    paneJson.innerHTML = `
      <div class="json-action-bar">
        <span class="tile-prop-label">RAW EVIDENCE JSON</span>
        <button class="btn sm" id="copy-evidence-json-btn">${uiIcon("copy", { size: 13 })} 复制 JSON</button>
      </div>
      <pre class="evidence-box-viewer font-mono">${esc(formattedJson)}</pre>
    `;
    $("#copy-evidence-json-btn")?.addEventListener("click", () => {
      navigator.clipboard.writeText(formattedJson).then(() => showToast("已复制证据 JSON 到剪贴板"));
    });
  }

  switchDrawerTab("actions");
  backdrop.classList.add("is-visible");
  drawer.classList.add("is-open");
}

function switchDrawerTab(tabKey) {
  document.querySelectorAll("#drawer-panel [data-drawer-tab]").forEach((btn) => {
    if (btn.dataset.drawerTab === tabKey) btn.classList.add("is-active");
    else btn.classList.remove("is-active");
  });
  document.querySelectorAll("#drawer-panel .drawer-tab-pane").forEach((pane) => {
    if (pane.id === `pane-tab-${tabKey}`) pane.classList.add("is-active");
    else pane.classList.remove("is-active");
  });
}

document.querySelectorAll("#drawer-panel [data-drawer-tab]").forEach((btn) => {
  btn.addEventListener("click", () => switchDrawerTab(btn.dataset.drawerTab));
});

function getAllKnownTags() {
  const tagSet = new Set(["manual", "captcha", "cloudflare", "turnstile", "2fa", "vip", "cookie", "token", "ai", "forum", "proxy"]);
  (state.tasks || []).forEach((t) => {
    if (t.tags) {
      t.tags.split(",").map((s) => s.trim().toLowerCase()).filter(Boolean).forEach((x) => tagSet.add(x));
    }
  });
  return Array.from(tagSet);
}

function initTagsPicker(containerSelector, hiddenInputSelector, customInputSelector, addBtnSelector, initialTags = "") {
  const container = $(containerSelector);
  const hiddenInput = $(hiddenInputSelector);
  const customInput = $(customInputSelector);
  const addBtn = $(addBtnSelector);
  if (!container || !hiddenInput) return;

  const currentTags = new Set(
    (initialTags || "")
      .split(",")
      .map((s) => s.trim().toLowerCase())
      .filter(Boolean)
  );

  const syncStateAndClasses = () => {
    hiddenInput.value = Array.from(currentTags).join(",");
    container.querySelectorAll('input[type="checkbox"]').forEach((cb) => {
      const isChecked = currentTags.has(cb.dataset.tag);
      cb.checked = isChecked;
      const pill = cb.closest(".tag-checkbox-pill");
      if (pill) {
        if (isChecked) pill.classList.add("is-checked");
        else pill.classList.remove("is-checked");
      }
    });
  };

  const renderTagsCloud = () => {
    const allTags = Array.from(new Set([...getAllKnownTags(), ...Array.from(currentTags)]));
    container.innerHTML = allTags.map((tag) => {
      const isChecked = currentTags.has(tag);
      return `
        <label class="tag-checkbox-pill ${isChecked ? "is-checked" : ""}">
          <input type="checkbox" data-tag="${esc(tag)}" ${isChecked ? "checked" : ""}>
          <span>${esc(tag)}</span>
        </label>
      `;
    }).join("");

    container.querySelectorAll('input[type="checkbox"]').forEach((cb) => {
      cb.addEventListener("change", (e) => {
        const val = e.target.dataset.tag;
        if (e.target.checked) {
          currentTags.add(val);
        } else {
          currentTags.delete(val);
        }
        hiddenInput.value = Array.from(currentTags).join(",");
        const pill = e.target.closest(".tag-checkbox-pill");
        if (pill) {
          if (e.target.checked) pill.classList.add("is-checked");
          else pill.classList.remove("is-checked");
        }
      });
    });

    syncStateAndClasses();
  };

  const addCustomTag = () => {
    if (!customInput) return;
    const val = (customInput.value || "").trim().toLowerCase().replace(/[,，]/g, "");
    if (val) {
      // 保证把当前界面上所有已勾选的 tag 都保留在 currentTags 中
      container.querySelectorAll('input[type="checkbox"]:checked').forEach((cb) => {
        if (cb.dataset.tag) currentTags.add(cb.dataset.tag);
      });
      currentTags.add(val);
      customInput.value = "";
      renderTagsCloud();
    }
  };

  container._currentAddCustomTag = addCustomTag;

  if (addBtn && !addBtn._pickerBound) {
    addBtn._pickerBound = true;
    addBtn.addEventListener("click", () => {
      if (typeof container._currentAddCustomTag === "function") {
        container._currentAddCustomTag();
      }
    });
  }
  if (customInput && !customInput._pickerBound) {
    customInput._pickerBound = true;
    customInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        if (typeof container._currentAddCustomTag === "function") {
          container._currentAddCustomTag();
        }
      }
    });
  }

  renderTagsCloud();
  return {
    removeTag: (tag) => {
      const val = (tag || "").trim().toLowerCase();
      currentTags.delete(val);
      syncStateAndClasses();
    },
    addTag: (tag) => {
      const val = (tag || "").trim().toLowerCase();
      if (val) currentTags.add(val);
      syncStateAndClasses();
    },
    getTags: () => Array.from(currentTags),
  };
}

function closeEvidenceDrawer() {
  const drawer = $("#drawer-panel");
  const backdrop = $("#drawer-backdrop");
  if (drawer) drawer.classList.remove("is-open");
  if (backdrop && !$("#site-drawer-panel")?.classList.contains("is-open")) {
    backdrop.classList.remove("is-visible");
  }
}

$("#drawer-close-btn")?.addEventListener("click", closeEvidenceDrawer);

$("#drawer-backdrop")?.addEventListener("click", () => {
  closeEvidenceDrawer();
  closeSiteDrawer();
});

/* ==========================================================================
   Filter & Rendering (Spread Responsive Magnetic Service Tiles)
   ========================================================================== */

function getManualTasks() {
  const manualList = (state.tasks || []).filter(isManualTask);
  let list = [...manualList];
  if (manualStatusFilter === "pending") {
    list = list.filter((t) => t.status !== "done" && t.status !== "OK" && t.status !== "ALREADY");
  } else if (manualStatusFilter === "done") {
    list = list.filter((t) => t.status === "done" || t.status === "OK" || t.status === "ALREADY");
  }
  if (manualSearchQuery) {
    const q = manualSearchQuery.toLowerCase();
    list = list.filter((t) =>
      (t.name && t.name.toLowerCase().includes(q)) ||
      (t.url && t.url.toLowerCase().includes(q)) ||
      (t.tags && t.tags.toLowerCase().includes(q)) ||
      (t.last_reason && t.last_reason.toLowerCase().includes(q))
    );
  }
  return { all: manualList, filtered: list };
}

function getFilteredTasks() {
  let list = (state.tasks || []).filter((t) => !isManualTask(t));
  // 平台（执行节点）筛选：任务行带 node 渠道参数（remote 合并清单）。
  // 非 remote/无 dispatch 数据时任务行没有 node 字段，node 筛选会得到空集——
  // 仅在 remote 模式应用。缺 node 的行按 default_node 归属（与节点 chip
  // 计数同口径，避免「计入计数却被筛选排除」的隐形行）。
  if (currentNodeFilter !== "全部" && state.dispatch && state.dispatch.mode === "remote") {
    const defaultNode = (state.dispatch.default_node || "mac");
    list = list.filter((t) => (t.node || defaultNode) === currentNodeFilter);
  }
  if (currentFilter === "待办") {
    list = list.filter(isPendingTask);
  } else if (currentFilter === "已完成") {
    list = list.filter(isDoneTask);
  } else if (currentFilter === "失败") {
    list = list.filter((t) => isFailedTask(t) && !isSuppressedTask(t));
  } else if (currentFilter === "确定性失败抑制" || currentFilter === "熔断") {
    list = list.filter(isSuppressedTask);
  } else if (currentFilter === "含资产") {
    list = list.filter((t) => t.last_balance != null || (t.last_balance_text && t.last_balance_text.trim() !== ""));
  } else if (currentFilter !== "全部") {
    // Check if filtering by category tag
    list = list.filter((t) => categorizeSite(t) === currentFilter);
  }

  if (searchQuery) {
    const q = searchQuery.toLowerCase();
    list = list.filter((t) =>
      (t.name && t.name.toLowerCase().includes(q)) ||
      (t.url && t.url.toLowerCase().includes(q)) ||
      (t.provider && t.provider.toLowerCase().includes(q)) ||
      (categorizeSite(t).toLowerCase().includes(q)) ||
      (t.last_balance_text && t.last_balance_text.toLowerCase().includes(q)) ||
      (t.last_reason && t.last_reason.toLowerCase().includes(q))
    );
  }

  // Sorting logic
  list.sort((a, b) => {
    if (currentSort === "balance_desc") {
      const balA = a.last_balance != null ? Number(a.last_balance) : -Infinity;
      const balB = b.last_balance != null ? Number(b.last_balance) : -Infinity;
      if (balA !== balB) return balB - balA;
      return (a.name || "").localeCompare(b.name || "", "zh-CN", { numeric: true, sensitivity: "base" });
    }
    if (currentSort === "balance_asc") {
      const balA = a.last_balance != null ? Number(a.last_balance) : Infinity;
      const balB = b.last_balance != null ? Number(b.last_balance) : Infinity;
      if (balA !== balB) return balA - balB;
      return (a.name || "").localeCompare(b.name || "", "zh-CN", { numeric: true, sensitivity: "base" });
    }
    if (currentSort === "import_desc") {
      // Newest import first: by site_created_at descending, fallback to site_id desc
      const timeA = a.site_created_at || "";
      const timeB = b.site_created_at || "";
      if (timeA && timeB && timeA !== timeB) return timeB.localeCompare(timeA);
      return (b.site_id || 0) - (a.site_id || 0);
    }
    if (currentSort === "import_asc") {
      // Oldest import first: by site_created_at ascending, fallback to site_id asc
      const timeA = a.site_created_at || "";
      const timeB = b.site_created_at || "";
      if (timeA && timeB && timeA !== timeB) return timeA.localeCompare(timeB);
      return (a.site_id || 0) - (b.site_id || 0);
    }
    if (currentSort === "alpha_asc") {
      // Alphabetical ascending (A → Z, Chinese Pinyin)
      return (a.name || "").localeCompare(b.name || "", "zh-CN", { numeric: true, sensitivity: "base" });
    }
    if (currentSort === "alpha_desc") {
      // Alphabetical descending (Z → A)
      return (b.name || "").localeCompare(a.name || "", "zh-CN", { numeric: true, sensitivity: "base" });
    }
    if (currentSort === "status") {
      // Status priority: pending (0) -> failed (1) -> suppressed (2) -> done (3)
      const rank = (t) => {
        if (t.status === "pending") return 0;
        if (t.status === "failed" || t.status === "FAIL") return 1;
        if (t.site_health_status === "suppressed") return 2;
        return 3;
      };
      return rank(a) - rank(b);
    }
    if (currentSort === "health") {
      // Health priority: suppressed first, then by failure count desc
      const isSuppA = a.site_health_status === "suppressed" ? 1 : 0;
      const isSuppB = b.site_health_status === "suppressed" ? 1 : 0;
      if (isSuppA !== isSuppB) return isSuppB - isSuppA;
      return (b.site_health_failures || 0) - (a.site_health_failures || 0);
    }
    return 0;
  });

  return list;
}

function renderTile(task, showAction = true) {
  const isDone = isDoneTask(task);
  const isFail = isFailedTask(task);
  const isSupp = isSuppressedTask(task);
  const isManual = isManualTask(task);
  const tileClass = isSupp ? "is-suppressed" : isDone ? "is-ok" : isFail ? "is-fail" : "is-pending";
  const pillClass = isSupp ? "is-suppressed" : isDone ? "is-ok" : isFail ? "is-fail" : "is-pending";
  const pillText = isSupp ? "熔断" : isDone ? "已打卡" : isFail ? "失败" : "待办";
  const safeUrl = (task.url && (task.url.startsWith("http://") || task.url.startsWith("https://"))) ? task.url : null;
  const svgIcon = getServiceSvgIcon(task.name, task.provider);
  const category = categorizeSite(task);

  return `
    <article class="homepage-tile ${tileClass} is-clickable" data-site-tile="${esc(task.name)}">
      <span class="tile-status-bar"></span>
      <div class="tile-head">
        <div class="tile-brand-box">
          <div class="tile-avatar-svg-box">${svgIcon}</div>
          <div class="tile-name-wrap">
            <div class="tile-title-row">
              <span class="tile-title">${esc(task.name)}</span>
              <span class="tile-category-tag">${esc(category)}</span>
              ${task.node ? `<span class="tile-category-tag node" title="执行渠道（节点）: ${esc(task.node)}">${uiIcon("monitor", { size: 11 })} ${esc(task.node)}</span>` : ""}
              ${task.cross_node_conflict ? `<span class="tile-category-tag conflict" title="同名站点在多个节点同时上报（${esc((task.competing_nodes || []).join(" / "))}），当前仅展示 ${esc(task.node || "默认节点")} 的状态，其他节点的结果可能被遮蔽">${uiIcon("alert-triangle", { size: 11 })} 跨节点冲突</span>` : ""}
              ${isManual ? `<span class="tile-category-tag manual">${uiIcon("user-check", { size: 11 })} 人工签到</span>` : ""}
              ${(isDone && (task.task_reward_text || task.last_reward_text)) ? `<span class="tile-reward-badge" title="本次签到所获奖励: ${esc(task.task_reward_text || task.last_reward_text)}">${uiIcon("gift", { size: 11 })} ${esc(task.task_reward_text || task.last_reward_text)}</span>` : ""}
              ${task.last_balance_text ? `<span class="tile-balance-badge" title="账户余额 (更新于 ${esc(task.balance_updated_at || '最近')})">${uiIcon("coin", { size: 11 })} ${esc(task.last_balance_text)}</span>` : ""}
            </div>
            ${safeUrl ? `<a href="${esc(safeUrl)}" target="_blank" rel="noopener noreferrer" class="tile-url-link" data-stop-prop="true">${esc(safeUrl)} ${uiIcon("external-link", { size: 11 })}</a>` : `<span class="tile-url-link">无直接 URL</span>`}
          </div>
        </div>
        <span class="tile-status-pill ${pillClass}">
          <span class="tile-pulse-dot"></span>
          ${pillText}
        </span>
      </div>

      <div class="tile-info-grid">
        <div>
          <div class="tile-prop-label">PROVIDER</div>
          <div class="tile-prop-val">${esc(task.provider || "auto")}</div>
        </div>
        <div>
          <div class="tile-prop-label">KEYCHAIN 凭据</div>
          <div class="tile-prop-val">${task.credential_ref ? `<code>${esc(task.credential_ref)}</code>` : `<span class="tile-prop-label">未绑定</span>`}</div>
        </div>
      </div>

      ${task.last_reason ? (
        isDone ? (
          task.last_reason === "manual_confirmed" ? `
            <div class="tile-reason-alert is-success" title="人工手动签到已确认完成">
              ${uiIcon("check-circle", { size: 12, className: "text-success" })} 人工打卡已确认
            </div>
          ` : ""
        ) : `
          <div class="tile-reason-alert" title="${esc(task.last_reason)}">
            ${uiIcon("alert-triangle", { size: 12, className: "text-warning" })} ${esc(task.last_reason)}
          </div>
        `
      ) : ""}

      <div class="tile-footer-bar">
        <span class="tile-prop-label">来源: ${esc(task.source || "system")}</span>
        ${showAction ? `
          <div class="tile-action-btns">
            ${isManual ? `
              ${safeUrl ? `<button class="btn sm" data-manual-checkin="${esc(task.name)}" data-url="${esc(safeUrl)}" data-stop-prop="true" title="在新标签页打开站点网页">${uiIcon("globe", { size: 12 })} 打开站点</button>` : ""}
              <button class="btn sm success" data-mark-complete="${esc(task.name)}" data-stop-prop="true" title="再点击一次可取消打卡，恢复为未打卡状态">${!isDone ? uiIcon("check", { size: 12 }) + " 标记完成" : uiIcon("undo", { size: 12 }) + " 已打卡"}</button>
            ` : `
              ${!isDone ? `
                <button class="btn sm success" data-mark-complete="${esc(task.name)}" data-stop-prop="true" title="手动签到完成后点击标记为已完成">${uiIcon("check", { size: 12 })} 标记完成</button>
              ` : `
                <button class="btn sm success" data-mark-complete="${esc(task.name)}" data-stop-prop="true" title="再点击一次可取消打卡，恢复为未打卡状态">${uiIcon("undo", { size: 12 })} 已打卡</button>
              `}
              <button class="btn sm primary" data-run-site="${esc(task.name)}" data-stop-prop="true" title="触发自动化打卡脚本">${uiIcon("play", { size: 12 })} 执行</button>
            `}
          </div>
        ` : `<span>-</span>`}
      </div>
    </article>
  `;
}

function renderTilesGrid(tasksList) {
  if (!tasksList || !tasksList.length) {
    return `<div class="empty-cell">暂无匹配站点数据</div>`;
  }
  return `
    <div class="homepage-tiles-grid">
      ${tasksList.map((task) => renderTile(task, true)).join("")}
    </div>
  `;
}

/* ==========================================================================
   SVG Historical Trend Charts Generator (100% Strict CSP Safe)
   ========================================================================== */

function generateTrendSvg(historyList, isMini = false) {
  if (!historyList || !historyList.length) {
    return `<div class="empty-cell">暂无历史走势数据</div>`;
  }

  const list = [...historyList].reverse(); // Oldest to newest (left to right)
  const n = list.length;
  const width = isMini ? 360 : 780;
  const height = isMini ? 120 : 200;
  const padLeft = isMini ? 25 : 45;
  const padRight = isMini ? 25 : 45;
  const padTop = isMini ? 15 : 25;
  const padBottom = isMini ? 25 : 35;

  const chartW = width - padLeft - padRight;
  const chartH = height - padTop - padBottom;

  const points = list.map((item, idx) => {
    const total = item.total || 1;
    const rate = Math.round(((item.done_count || 0) / total) * 100);
    const x = n === 1 ? padLeft + chartW / 2 : padLeft + (idx / (n - 1)) * chartW;
    const y = padTop + chartH - (rate / 100) * chartH;
    return { x, y, rate, day: item.day ? item.day.substring(5) : `${idx + 1}` };
  });

  const lineD = points.map((p, i) => `${i === 0 ? "M" : "L"} ${p.x.toFixed(1)} ${p.y.toFixed(1)}`).join(" ");
  const areaD = `${lineD} L ${points[points.length - 1].x.toFixed(1)} ${(padTop + chartH).toFixed(1)} L ${points[0].x.toFixed(1)} ${(padTop + chartH).toFixed(1)} Z`;

  return `
    <svg class="chart-svg" viewBox="0 0 ${width} ${height}">
      <defs>
        <linearGradient id="trendAreaGrad" x1="0%" y1="0%" x2="0%" y2="100%">
          <stop offset="0%" stop-color="#3b82f6" stop-opacity="0.35"/>
          <stop offset="100%" stop-color="#3b82f6" stop-opacity="0.0"/>
        </linearGradient>
      </defs>

      <!-- Grid Lines & Y-Axis Scale -->
      <line x1="${padLeft}" y1="${padTop}" x2="${width - padRight}" y2="${padTop}" class="chart-grid-line"/>
      <line x1="${padLeft}" y1="${padTop + chartH / 2}" x2="${width - padRight}" y2="${padTop + chartH / 2}" class="chart-grid-line"/>
      <line x1="${padLeft}" y1="${padTop + chartH}" x2="${width - padRight}" y2="${padTop + chartH}" class="chart-grid-line"/>

      ${!isMini ? `
        <text x="${padLeft - 8}" y="${padTop + 4}" class="chart-scale-text" text-anchor="end">100%</text>
        <text x="${padLeft - 8}" y="${(padTop + chartH / 2 + 4).toFixed(1)}" class="chart-scale-text" text-anchor="end">50%</text>
        <text x="${padLeft - 8}" y="${(padTop + chartH + 4).toFixed(1)}" class="chart-scale-text" text-anchor="end">0%</text>
      ` : ""}

      <!-- Area and Line -->
      <path d="${areaD}" class="chart-area"/>
      <path d="${lineD}" class="chart-line"/>

      <!-- Points & Labels -->
      ${points.map((p) => `
        <circle cx="${p.x.toFixed(1)}" cy="${p.y.toFixed(1)}" r="4.5" class="chart-point">
          <title>${p.day}: 成功率 ${p.rate}%</title>
        </circle>
        <text x="${p.x.toFixed(1)}" y="${(padTop + chartH + 18).toFixed(1)}" class="chart-axis-text">${p.day}</text>
        ${!isMini ? `<text x="${p.x.toFixed(1)}" y="${(p.y - 8).toFixed(1)}" class="chart-val-text">${p.rate}%</text>` : ""}
      `).join("")}
    </svg>
  `;
}

/* ==========================================================================
   Master Render Pipeline & Modular View Sub-renderers
   ========================================================================== */

function getTaskFilterCount(filterKey, tasks, counts) {
  if (filterKey === "全部") return tasks.length;
  if (filterKey === "待办") return counts.pending;
  if (filterKey === "已完成") return counts.done;
  if (filterKey === "失败") return counts.failed;
  if (filterKey === "熔断" || filterKey === "确定性失败抑制") return counts.suppressed;
  if (filterKey === "含资产") return counts.withBalance || 0;
  return tasks.filter((t) => categorizeSite(t) === filterKey).length;
}

function computeTaskStats() {
  const autoTasks = (state.tasks || []).filter((t) => !isManualTask(t));
  const totalTasks = autoTasks.length;
  const counts = { pending: 0, done: 0, failed: 0, suppressed: 0, withBalance: 0 };
  let totalUsd = 0;
  let totalCny = 0;
  let totalPoints = 0;

  (state.tasks || []).forEach((task) => {
    const hasBal = task.last_balance != null || (task.last_balance_text && task.last_balance_text.trim() !== "");
    if (hasBal) counts.withBalance++;

    if (task.last_balance != null) {
      const amt = Number(task.last_balance);
      const cur = (task.last_balance_currency || "").toUpperCase();
      const text = (task.last_balance_text || "").toLowerCase();
      if (cur === "CNY" || text.includes("¥") || text.includes("cny") || text.includes("元")) {
        totalCny += amt;
      } else if (cur === "POINTS" || text.includes("积分") || text.includes("point") || text.includes("点")) {
        totalPoints += amt;
      } else {
        totalUsd += amt;
      }
    }
  });

  autoTasks.forEach((task) => {
    if (isSuppressedTask(task)) counts.suppressed++;
    if (isDoneTask(task)) counts.done++;
    else if (isFailedTask(task) && !isSuppressedTask(task)) counts.failed++;
    else if (isPendingTask(task)) counts.pending++;
  });
  const successRate = totalTasks ? Math.round((counts.done / totalTasks) * 100) : 0;
  const totalAllSites = (state.tasks || []).length;
  const balanceCoveragePct = totalAllSites ? Math.round((counts.withBalance / totalAllSites) * 100) : 0;
  return { autoTasks, totalTasks, counts, successRate, totalUsd, totalCny, totalPoints, balanceCoveragePct };
}

function renderGlobalBadges(stats) {
  const { totalTasks, counts, successRate } = stats;
  $("#sidebar-pending-badge").textContent = String(totalTasks);
  $("#sidebar-runs-badge").textContent = String((state.runs || []).length);
  $("#sidebar-jobs-badge").textContent = String((state.jobs || []).length);
  $("#sidebar-health-badge").textContent = String(counts.suppressed);

  $("#kpi-done").textContent = String(counts.done);
  $("#kpi-pending").textContent = String(counts.pending);
  $("#kpi-failed").textContent = String(counts.failed);
  $("#kpi-rate").textContent = `${successRate}%`;

  $("#overview-total-tasks").textContent = String(totalTasks);
  $("#overview-creds-count").textContent = String((state.credentials || []).length);
  $("#overview-jobs-count").textContent = String((state.jobs || []).filter((j) => j.status === "queued" || j.status === "running").length);
  $("#overview-health-count").textContent = String(counts.suppressed);
}

function renderOverviewView(stats = computeTaskStats()) {
  const overviewTrendChart = $("#overview-trend-chart");
  if (overviewTrendChart) {
    overviewTrendChart.innerHTML = generateTrendSvg(state.history || [], true);
  }

  // RFC-043: Account Balances & Quota Overview
  const overviewBalanceBody = $("#overview-balance-body");
  if (overviewBalanceBody) {
    const allTasks = state.tasks || [];
    const withBalTasks = allTasks.filter((t) => t.last_balance != null || (t.last_balance_text && t.last_balance_text.trim() !== ""));
    const { totalUsd, totalCny, totalPoints, counts, balanceCoveragePct } = stats;

    // Top 6 balance sites (highest numeric value first)
    const topSites = [...withBalTasks]
      .filter((t) => t.last_balance != null)
      .sort((a, b) => Number(b.last_balance) - Number(a.last_balance))
      .slice(0, 6);

    overviewBalanceBody.innerHTML = `
      <div class="balance-stat-grid">
        <div class="balance-stat-box">
          <div class="balance-stat-icon usd">${uiIcon("coin", { size: 22 })}</div>
          <div class="balance-stat-content">
            <div class="balance-stat-val">$${totalUsd.toFixed(2)}</div>
            <div class="balance-stat-label">美元资产聚合 (USD · New API)</div>
          </div>
        </div>
        <div class="balance-stat-box">
          <div class="balance-stat-icon cny">${uiIcon("coin", { size: 22 })}</div>
          <div class="balance-stat-content">
            <div class="balance-stat-val">¥${totalCny.toFixed(2)}</div>
            <div class="balance-stat-label">人民币余额汇总 (CNY 国内平台)</div>
          </div>
        </div>
        <div class="balance-stat-box">
          <div class="balance-stat-icon points">${uiIcon("sparkles", { size: 22 })}</div>
          <div class="balance-stat-content">
            <div class="balance-stat-val">${Math.round(totalPoints)}</div>
            <div class="balance-stat-label">积分与点数总计 (POINTS)</div>
          </div>
        </div>
        <div class="balance-stat-box">
          <div class="balance-stat-icon coverage">${uiIcon("shield-check", { size: 22 })}</div>
          <div class="balance-stat-content">
            <div class="balance-stat-val">${counts.withBalance} / ${allTasks.length} <span class="text-xs text-muted">(${balanceCoveragePct}%)</span></div>
            <div class="balance-stat-label">资产采集覆盖率 (Quota Coverage)</div>
          </div>
        </div>
      </div>

      ${topSites.length ? `
        <div class="balance-leaderboard-card">
          <div class="balance-leaderboard-head">
            <div class="balance-leaderboard-title">
              ${uiIcon("trending-up", { size: 16, className: "text-success" })}
              <span>头部资产站点快照 (Top Balance Sites)</span>
            </div>
            <span class="text-xs text-muted">点击卡片可直接调出资产流水与抽屉调整</span>
          </div>
          <div class="balance-top-items-grid">
            ${topSites.map((s) => `
              <div class="balance-top-item" data-open-balance-site="${esc(s.name)}">
                <div class="balance-top-item-name" title="${esc(s.name)}">
                  <strong>${esc(s.name)}</strong>
                </div>
                <div>
                  <span class="tile-balance-badge">${uiIcon("coin", { size: 12 })} ${esc(s.last_balance_text || `$${Number(s.last_balance).toFixed(2)}`)}</span>
                </div>
              </div>
            `).join("")}
          </div>
        </div>
      ` : `
        <div class="empty-cell">
          暂无已记录资产的站点，可通过每日自动化签到采集或在站点抽屉中手动录入。
        </div>
      `}
    `;

    overviewBalanceBody.querySelectorAll("[data-open-balance-site]").forEach((el) => {
      el.addEventListener("click", () => {
        const name = el.getAttribute("data-open-balance-site");
        if (name) {
          openSiteDetailDrawer(name);
          switchSiteDrawerTab("balance");
        }
      });
    });
  }

  // Jump to balance tasks button
  $("#jump-to-balance-tasks-btn")?.addEventListener("click", () => {
    currentFilter = "含资产";
    currentSort = "balance_desc";
    const sortSelect = $("#tasks-sort-select");
    if (sortSelect) sortSelect.value = "balance_desc";
    switchView("tasks");
    render("tasks");
  });

  const overviewRunsTbody = $("#overview-runs-tbody");
  if (overviewRunsTbody) {
    const recent = (state.runs || []).slice(0, 5);
    overviewRunsTbody.innerHTML = recent.length ? recent.map((r) => {
      const items = r.items || [];
      const okCount = items.filter((i) => i.status === "OK" || i.status === "ALREADY").length;
      return `
        <tr>
          <td><strong>#${r.id}</strong></td>
          <td><code>${esc(r.source)}</code></td>
          <td>${esc(r.started_at)}</td>
          <td>
            <span class="tile-status-pill ${r.exit_code === 0 ? "is-ok" : "is-fail"}">
              <span class="tile-pulse-dot"></span>
              exit ${r.exit_code ?? "-"}
            </span>
          </td>
          <td>${okCount} / ${items.length} 成功</td>
          <td><button class="btn sm" data-jump-run-id="${r.id}">查看明细 ${uiIcon("arrow-right", { size: 12 })}</button></td>
        </tr>
      `;
    }).join("") : `<tr><td colspan="6" class="empty-cell">暂无运行历史记录</td></tr>`;

    overviewRunsTbody.querySelectorAll("[data-jump-run-id]").forEach((btn) => {
      btn.addEventListener("click", () => {
        switchView("history");
        const runId = btn.getAttribute("data-jump-run-id");
        const el = document.getElementById(`run-batch-${runId}`);
        if (el) el.scrollIntoView({ behavior: "smooth" });
      });
    });
  }

  const overviewAiBody = $("#overview-ai-body");
  if (overviewAiBody) {
    const inspection = state.ai_inspection;
    if (!inspection) {
      overviewAiBody.innerHTML = `
        <div class="empty-cell">
          <div class="mb-xs">${uiIcon("bot", { size: 28, className: "text-muted" })}</div>
          <div>今日全量批次尚未生成 AI 智能质检报告</div>
          <div class="text-xs text-muted mt-xs">每日 08:10 批次执行结束后，系统将自动调用大模型进行失败归因分析与自愈决策</div>
        </div>
      `;
    } else {
      let structured = {};
      try {
        structured = typeof inspection.structured_json === "string"
          ? JSON.parse(inspection.structured_json || "{}")
          : (inspection.structured_json || {});
      } catch (e) {
        structured = {};
      }

      let remediationLog = [];
      try {
        remediationLog = typeof inspection.remediation_log === "string"
          ? JSON.parse(inspection.remediation_log || "[]")
          : (inspection.remediation_log || []);
      } catch (e) {
        remediationLog = [];
      }

      const sites = structured.inspections || structured.sites || [];
      const catLabels = {
        transient_flake: "偶发抖动",
        auth_expired: "凭据过期",
        upstream_disabled: "上游关停",
        upstream_offline: "服务离线",
        selector_drift: "页面改版",
        unknown: "未知归因",
      };

      overviewAiBody.innerHTML = `
        <div class="ai-inspection-wrap">
          <div class="ai-inspection-header">
            <div class="ai-inspection-meta">
              <strong>${uiIcon("bot", { size: 14 })} ${esc(inspection.model)}</strong>
              ${structured.channel_name ? `<span class="badge is-ok ml-xs">${esc(structured.channel_name)}</span>` : ""}
              <span class="text-xs text-muted ml-xs">| 状态: <span class="${inspection.status === 'success' || inspection.status === 'ok' ? 'text-success font-bold' : 'text-warning font-bold'}">${esc(inspection.status)}</span></span>
              <span class="text-xs text-muted ml-xs">| 耗时: ${Number(inspection.latency_ms || 0)}ms</span>
              <span class="text-xs text-muted ml-xs">| Token: ${Number(inspection.prompt_tokens || 0)} in / ${Number(inspection.completion_tokens || 0)} out</span>
            </div>
            <div class="text-xs text-muted font-mono">质检时间: ${esc(inspection.created_at || "-")}</div>
          </div>
          ${(structured.fallback_chain && structured.fallback_chain.length > 0) ? `
            <div class="tile-reason-alert mb-xs text-xs">
              <strong>⚠️ 触发容灾降级：</strong>主用渠道异常（${esc(structured.fallback_chain.join("；"))}），已自动级联降级至备用渠道分析。
            </div>
          ` : ""}
          ${inspection.summary ? `
            <div class="ai-inspection-summary">
              <strong>AI 质检总评：</strong>${esc(inspection.summary)}
            </div>
          ` : ""}
          ${remediationLog.length > 0 ? `
            <div class="ai-remediation-summary text-xs mb-xs">
              <strong>自愈操作跟踪：</strong>
              ${remediationLog.map((r) => `<span class="badge ${r.status === 'success' || r.status === 'scheduled' ? 'is-ok' : 'is-fail'}">${esc(r.site_name)}: ${esc(r.action)} (${esc(r.status)})</span>`).join(" ")}
            </div>
          ` : ""}
          ${sites.length ? `
            <div class="ai-inspection-list">
              ${sites.map((site) => {
                const siteName = site.site || site.site_name || "未知站点";
                const actionText = site.suggested_action || site.recommended_action || "";
                const cat = site.category || "unknown";
                const catLabel = catLabels[cat] || cat;
                const confPct = Math.round((Number(site.confidence) || 0) * 100);
                return `
                  <div class="ai-site-card">
                    <div class="ai-site-header">
                      <span class="ai-site-name">${esc(siteName)}</span>
                      <div class="ai-site-tags">
                        <span class="ai-badge ${esc(cat)}">${esc(catLabel)} · 置信度 ${confPct}%</span>
                        ${site.can_auto_retry ? '<span class="ai-badge transient_flake">可自动重试</span>' : ''}
                      </div>
                    </div>
                    <div class="ai-site-cause"><strong>根因定性：</strong>${esc(site.root_cause || "-")}</div>
                    ${actionText ? `<div class="ai-site-action"><strong>自愈建议：</strong>${esc(actionText)}</div>` : ''}
                    ${site.evidence_snippet ? `<div class="tile-prop-val text-xs text-muted font-mono mt-xs">证据片段: ${esc(site.evidence_snippet)}</div>` : ''}
                  </div>
                `;
              }).join("")}
            </div>
          ` : `
            <div class="empty-cell">本次质检无异常站点需归因（批次全量成功或未识别到失败站点）</div>
          `}
        </div>
      `;
    }
  }
}

function renderTasksView(stats) {
  const { autoTasks, totalTasks, counts } = stats;
  // 节点下线/改名后陈旧筛选自愈：必须在 getFilteredTasks() 之前执行，否则
  // 高亮回落「全部」而网格仍按已不存在的旧节点名硬滤（0 卡片、无提示）。
  if (currentNodeFilter !== "全部" && state.dispatch && state.dispatch.mode === "remote") {
    const liveNames = (state.dispatch.nodes || []).map((n) => n.name).filter(Boolean);
    if (liveNames.length && !liveNames.includes(currentNodeFilter)) currentNodeFilter = "全部";
  }
  const filteredTasks = getFilteredTasks();
  $("#tasks-header-count").textContent = `${filteredTasks.length} / ${totalTasks}`;

  const chips = $("#tasks-filter-chips");
  if (chips) {
    const suggestions = [
      `全部 (${totalTasks})`,
      `待办 (${counts.pending})`,
      `已完成 (${counts.done})`,
      `失败 (${counts.failed})`,
    ];
    if (counts.suppressed > 0) suggestions.push(`熔断 (${counts.suppressed})`);
    if (counts.withBalance > 0) suggestions.push(`含资产 (${counts.withBalance})`);
    chips.setAttribute("suggestions", JSON.stringify(suggestions));
    const activeCount = getTaskFilterCount(currentFilter, autoTasks, counts);
    chips.setAttribute("active", `${currentFilter} (${activeCount})`);
  }

  // 平台（执行节点）筛选行：remote 模式下按节点拆分清单，一眼看清
  // 每个平台各自有多少待签。与状态/Tag 筛选正交叠加。
  const nodeChips = $("#tasks-node-filter-chips");
  if (nodeChips) {
    const dispatch = state.dispatch;
    if (dispatch && dispatch.mode === "remote" && Array.isArray(dispatch.nodes) && dispatch.nodes.length) {
      const nodeNames = dispatch.nodes.map((n) => n.name).filter(Boolean);
      const allPending = autoTasks.filter(isPendingTask).length;
      const suggestions = [`全部 (${autoTasks.length})`].concat(
        nodeNames.map((name) => {
          const rows = autoTasks.filter((t) => (t.node || dispatch.default_node || "mac") === name);
          const pend = rows.filter(isPendingTask).length;
          return `${name} (${rows.length}${pend ? ` · 待签${pend}` : " · 全签"})`;
        })
      );
      nodeChips.classList.add("is-visible");
      nodeChips.setAttribute("suggestions", JSON.stringify(suggestions));
      const activeSug = currentNodeFilter === "全部"
        ? `全部 (${autoTasks.length})`
        // 精确到 "名称 (" 前缀：startsWith(名称) 会在节点名互为前缀时
        // （win / win-x）点亮错误的 chip（2026-11-07 review）。
        : suggestions.find((s) => s.startsWith(`${currentNodeFilter} (`)) || `全部 (${autoTasks.length})`;
      nodeChips.setAttribute("active", activeSug);
    } else {
      nodeChips.classList.remove("is-visible");
    }
  }

  const tasksTilesContainer = $("#tasks-tiles-container");
  if (tasksTilesContainer) {
    tasksTilesContainer.innerHTML = renderTilesGrid(filteredTasks);
  }
}

function renderManualView() {
  const { all: manualAll, filtered: manualFiltered } = getManualTasks();
  const manualPendingCount = manualAll.filter((t) => t.status === "pending" || t.status === "failed" || t.status === "FAIL").length;
  const manualDoneCount = manualAll.filter((t) => t.status === "done" || t.status === "OK" || t.status === "ALREADY").length;
  const manualRate = manualAll.length ? Math.round((manualDoneCount / manualAll.length) * 100) : 0;

  $("#sidebar-manual-badge").textContent = String(manualAll.length);
  const manualHeaderCount = $("#manual-header-count");
  if (manualHeaderCount) manualHeaderCount.textContent = `${manualFiltered.length} / ${manualAll.length}`;

  const manualKpiTotal = $("#manual-kpi-total");
  if (manualKpiTotal) manualKpiTotal.textContent = String(manualAll.length);
  const manualKpiPending = $("#manual-kpi-pending");
  if (manualKpiPending) manualKpiPending.textContent = String(manualPendingCount);
  const manualKpiDone = $("#manual-kpi-done");
  if (manualKpiDone) manualKpiDone.textContent = String(manualDoneCount);
  const manualKpiRate = $("#manual-kpi-rate");
  if (manualKpiRate) manualKpiRate.textContent = `${manualRate}%`;

  const manualChips = $("#manual-filter-chips");
  if (manualChips) {
    const suggestions = [
      `全部 (${manualAll.length})`,
      `待办 (${manualPendingCount})`,
      `已完成 (${manualDoneCount})`,
    ];
    manualChips.setAttribute("suggestions", JSON.stringify(suggestions));
    const activeLabel = manualStatusFilter === "pending"
      ? `待办 (${manualPendingCount})`
      : manualStatusFilter === "done"
        ? `已完成 (${manualDoneCount})`
        : `全部 (${manualAll.length})`;
    manualChips.setAttribute("active", activeLabel);
  }

  const manualTilesContainer = $("#manual-tiles-container");
  if (manualTilesContainer) {
    if (!manualAll.length) {
      manualTilesContainer.innerHTML = `
        <div class="empty-cell manual-empty">
          <div class="empty-cell-icon">${uiIcon("user-check", { size: 32 })}</div>
          <div class="empty-cell-title">暂无被标记为「人工签到」的站点</div>
          <div class="tile-prop-label">
            如某个站点需要过人工验证码 (Turnstile/Geetest) 或 2FA 登录，可点击站点卡片进入详情页，在「站点资料与配置」中将签到模式切换为「手动签到」。该站点将自动从此专区集中管理，并在每日 08:10 批次中自动跳过。
          </div>
        </div>
      `;
    } else if (!manualFiltered.length) {
      manualTilesContainer.innerHTML = `<div class="empty-cell">当前筛选条件下暂无人工站点数据</div>`;
    } else {
      manualTilesContainer.innerHTML = renderTilesGrid(manualFiltered);
    }
  }
}

function renderHistoryView(stats) {
  const historyList = state.history || [];
  let totalSuccessEver = 0;
  let totalTasksSum = 0;
  let successSum = 0;

  historyList.forEach((h) => {
    totalSuccessEver += (h.done_count || 0);
    totalTasksSum += (h.total || 0);
    successSum += (h.done_count || 0);
  });

  const avgSuccessRate = totalTasksSum > 0 ? Math.round((successSum / totalTasksSum) * 100) : (stats ? stats.successRate : 0);

  $("#history-kpi-avg-rate").textContent = `${avgSuccessRate}%`;
  $("#history-kpi-total-runs").textContent = String(state.total_runs_count !== undefined ? state.total_runs_count : (state.runs || []).length);
  $("#history-kpi-days-count").textContent = `${historyList.length || 1} 天`;
  $("#history-kpi-total-success").textContent = String(totalSuccessEver);

  const historyCurveChart = $("#history-curve-chart");
  if (historyCurveChart) {
    historyCurveChart.innerHTML = generateTrendSvg(historyList, false);
  }

  const historyDailyTbody = $("#history-daily-tbody");
  if (historyDailyTbody) {
    historyDailyTbody.innerHTML = historyList.length ? historyList.map((h) => {
      const rate = h.total ? Math.round(((h.done_count || 0) / h.total) * 100) : 0;
      return `
        <tr>
          <td><strong>${esc(h.day)}</strong></td>
          <td>${h.total}</td>
          <td><span class="text-success font-mono font-bold">${h.done_count || 0}</span></td>
          <td><span class="text-danger font-mono">${h.fail_count || 0}</span></td>
          <td><span class="text-warning font-mono">${h.pending_count || 0}</span></td>
          <td>
            <span class="tile-status-pill ${rate >= 80 ? "is-ok" : rate >= 50 ? "is-pending" : "is-fail"}">
              <span class="tile-pulse-dot"></span>
              ${rate}%
            </span>
          </td>
        </tr>
      `;
    }).join("") : `<tr><td colspan="6" class="empty-cell">暂无历史按日统计数据</td></tr>`;
  }

  const historyContainer = $("#history-batches-container");
  if (historyContainer) {
    const runsList = state.runs || [];
    historyContainer.innerHTML = runsList.length ? runsList.map((run) => {
      const items = run.items || [];
      const okCount = items.filter((i) => i.status === "OK" || i.status === "ALREADY").length;
      const failCount = items.length - okCount;

      return `
        <div class="content-card mb-sm" id="run-batch-${run.id}">
          <div class="content-card-head">
            <div>
              <strong>批次 #${run.id}</strong>
              <span class="tile-status-pill ${run.exit_code === 0 ? "is-ok" : "is-fail"} ml-xs">
                <span class="tile-pulse-dot"></span>
                Exit ${run.exit_code ?? "-"}
              </span>
              <span class="tile-prop-label ml-xs">来源: <code>${esc(run.source)}</code> · 启动于: ${esc(run.started_at)}</span>
            </div>
            <div class="tile-prop-val">
              <span class="text-success">${okCount} 成功</span> / <span class="text-danger">${failCount} 失败</span>
            </div>
          </div>
          <div class="table-responsive">
            <table class="modern-table">
              <thead>
                <tr>
                  <th>站点名称</th>
                  <th>状态</th>
                  <th>Provider</th>
                  <th>耗时</th>
                  <th>结果摘要</th>
                  <th>证据</th>
                </tr>
              </thead>
              <tbody>
                ${items.map((item, idx) => {
                  const isOk = item.status === "OK" || item.status === "ALREADY";
                  return `
                    <tr>
                      <td><strong>${esc(item.site_name)}</strong></td>
                      <td>
                        <span class="tile-status-pill ${isOk ? "is-ok" : "is-fail"}">
                          <span class="tile-pulse-dot"></span>
                          ${esc(item.status)}
                        </span>
                      </td>
                      <td><code>${esc(item.provider || "-")}</code></td>
                      <td>${item.latency_ms || 0} ms</td>
                      <td>${item.reason ? `<span class="text-danger">${esc(item.reason)}</span>` : `<span class="text-success">打卡成功</span>`}</td>
                      <td><button class="btn sm" data-open-drawer-idx="${run.id}-${idx}">查看证据 ${uiIcon("arrow-right", { size: 12 })}</button></td>
                    </tr>
                  `;
                }).join("")}
              </tbody>
            </table>
          </div>
        </div>
      `;
    }).join("") : `<div class="empty-cell">暂无历史批次数据</div>`;

    runsList.forEach((run) => {
      (run.items || []).forEach((item, idx) => {
        const btn = document.querySelector(`[data-open-drawer-idx="${run.id}-${idx}"]`);
        if (btn) {
          btn.onclick = () => openEvidenceDrawer(`批次 #${run.id} · ${item.site_name}`, `启动于: ${run.started_at}`, item);
        }
      });
    });
  }
}

function renderQueueView() {
  const nodeBar = $("#dispatch-node-bar");
  if (nodeBar) {
    const dispatch = state.dispatch;
    if (dispatch && dispatch.mode === "remote") {
      nodeBar.classList.add("is-visible");
      const nodes = dispatch.nodes || [];
      nodeBar.innerHTML = nodes.map((n) => `
        <span class="tile-status-pill ${n.online ? "is-ok" : "is-fail"}">
          <span class="tile-pulse-dot"></span>
          节点 ${esc(n.name)} · ${n.online ? "在线" : "离线"}
        </span>`).join("")
        + `<span class="dispatch-node-hint">作业由面板经 EasyTier 直推节点执行（无轮询）</span>`;
    } else {
      nodeBar.classList.remove("is-visible");
      nodeBar.innerHTML = "";
    }
  }
  const jobsTbody = $("#jobs-tbody");
  if (jobsTbody) {
    const jobsList = state.jobs || [];
    jobsTbody.innerHTML = jobsList.length ? jobsList.map((j) => `
      <tr>
        <td><strong>#${j.id}</strong></td>
        <td><code>${esc(j.kind)}</code>${j.node ? `<span class="dispatch-job-node"> · ${esc(j.node)}</span>` : ""}</td>
        <td>${esc(j.created_at)}</td>
        <td>
          <span class="tile-status-pill ${j.status === "done" ? "is-ok" : j.status === "failed" ? "is-fail" : "is-pending"}">
            <span class="tile-pulse-dot"></span>
            ${esc(j.status)}
          </span>
        </td>
        <td>${j.exit_code !== null ? `<code>${j.exit_code}</code>` : `<span class="text-warning">排队中...</span>`}</td>
        <td>${j.message ? `<pre class="evidence-box-viewer job-queue font-mono">${esc(j.message)}</pre>` : "-"}</td>
      </tr>
    `).join("") : `<tr><td colspan="6" class="empty-cell">暂无作业队列记录</td></tr>`;
  }
}

function renderHealthView() {
  const healthTilesContainer = $("#health-tiles-container");
  if (healthTilesContainer) {
    const suppressedTasks = (state.tasks || []).filter((t) => t.site_health_status === "suppressed" || t.status === "failed" || t.status === "FAIL");
    healthTilesContainer.innerHTML = suppressedTasks.length ? renderTilesGrid(suppressedTasks) : `<div class="empty-cell">当前所有站点健康状态良好，无熔断或严重异常站点。</div>`;
  }
}

function renderCredentialsView() {
  const credsTbody = $("#credentials-tbody");
  if (credsTbody) {
    const credsList = state.credentials || [];
    credsTbody.innerHTML = credsList.length ? credsList.map((c) => `
      <tr>
        <td><strong>${esc(c.site || "未绑定站点")}</strong></td>
        <td><span class="tile-status-pill is-pending"><span class="tile-pulse-dot"></span>${esc(c.kind)}</span></td>
        <td>${esc(c.label || "-")}</td>
        <td><code>${esc(c.ref)}</code></td>
        <td>${esc(c.updated_at)}</td>
        <td><button class="btn sm danger" data-del-cred="${esc(c.ref)}">${uiIcon("trash", { size: 12 })} 删除凭据</button></td>
      </tr>
    `).join("") : `<tr><td colspan="6" class="empty-cell">暂无保存的凭据引用</td></tr>`;
  }
}

function render(target = null) {
  const stats = computeTaskStats();
  if (target === "tasks") {
    renderTasksView(stats);
    initTileActionDelegation();
    return;
  }
  if (target === "manual") {
    renderManualView();
    initTileActionDelegation();
    return;
  }

  // Full render pipeline
  renderGlobalBadges(stats);
  renderOverviewView(stats);
  renderTasksView(stats);
  renderManualView();
  renderHistoryView(stats);
  renderQueueView();
  renderHealthView();
  renderCredentialsView();
  initTileActionDelegation();
}

let tileDelegationInitialized = false;
function initTileActionDelegation() {
  if (tileDelegationInitialized) return;
  tileDelegationInitialized = true;

  document.addEventListener("click", (e) => {
    const markBtn = e.target.closest("[data-mark-complete]");
    if (markBtn) {
      e.stopPropagation();
      markTaskManuallyComplete(markBtn.dataset.markComplete, markBtn);
      return;
    }
    const manualBtn = e.target.closest("[data-manual-checkin]");
    if (manualBtn) {
      e.stopPropagation();
      handleManualCheckin(manualBtn.dataset.manualCheckin, manualBtn.dataset.url);
      return;
    }
    const runBtn = e.target.closest("[data-run-site]");
    if (runBtn) {
      e.stopPropagation();
      triggerRun([runBtn.dataset.runSite], runBtn);
      return;
    }
    const openSiteBtn = e.target.closest("[data-open-site-detail]");
    if (openSiteBtn) {
      e.stopPropagation();
      openSiteDetailDrawer(openSiteBtn.dataset.openSiteDetail);
      return;
    }
    const delCredBtn = e.target.closest("[data-del-cred]");
    if (delCredBtn) {
      e.stopPropagation();
      const ref = delCredBtn.dataset.delCred;
      showConfirm({
        title: "删除凭据确认",
        message: "确认删除该凭据？\n\n删除后将无法恢复，自动签到将无法获取该凭据。",
        confirmText: "确认删除",
        cancelText: "取消",
        danger: true,
        icon: "alert-triangle",
      }).then((confirmed) => {
        if (!confirmed) return;
        return api("/api/credentials/delete", { ref })
          .then(async (delRes) => {
            await load();
            if (delRes.queued && delRes.mode === "remote") {
              showToast(`已发布凭据删除指令至节点 ${delRes.node || "mac"}（作业 #${delRes.job_id}）...`, "info");
              const settled = await trackDispatchJob(delRes.job_id, 20000);
              if (settled && settled.status === "done") {
                showToast("凭据已从节点 Keychain 删除", "success");
              } else if (settled) {
                showToast(`节点删除凭据失败（作业 #${delRes.job_id}）：${settled.message || settled.status}`, "error");
              } else {
                showToast(`作业 #${delRes.job_id} 仍在执行。`, "info");
              }
            } else {
              showToast("凭据已安全移除", "success");
            }
          })
          .catch((err) => showToast(err.message, "error"));
      });
      return;
    }
    const tile = e.target.closest("[data-site-tile]");
    if (tile && !e.target.closest("[data-stop-prop]")) {
      openSiteDetailDrawer(tile.dataset.siteTile);
      return;
    }
  });
}

/* ==========================================================================
   Actions & Forms
   ========================================================================== */

function handleManualCheckin(siteName, url) {
  if (url && (url.startsWith("http://") || url.startsWith("https://"))) {
    window.open(url, "_blank", "noopener,noreferrer");
    showToast(`已在新标签页打开「${siteName}」，完成后请点击「标记完成」`, "info");
  } else {
    showToast(`站点「${siteName}」未配置入口 URL`, "error");
  }
}

function getTodayString() {
  const d = new Date();
  const year = d.getFullYear();
  const month = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
}

// Poll /api/state until the given dispatch job reaches a terminal state
// (done/failed) or the deadline passes. Returns the job record, or null on
// timeout. Each cycle refreshes state, so task cards update live as the
// node executes and syncs its DB back to the panel. Fast jobs (manual
// completion, config writes) finish in ~1s, so the first poll fires after
// 400ms and the interval backs off to the 2s idle cadence.
// Poll /api/state until the named site disappears from the unified task
// list (replica sync echo) or the deadline passes. Returns true when gone.
async function waitForSiteGone(siteName, timeoutMs = 45000) {
  const deadline = Date.now() + timeoutMs;
  let delayMs = 1500;
  while (Date.now() < deadline) {
    await new Promise((r) => setTimeout(r, delayMs));
    delayMs = Math.min(delayMs * 2, 4000);
    try {
      await load();
      const stillThere = (state.tasks || []).some((t) => t.name === siteName);
      if (!stillThere) return true;
    } catch {}
  }
  return false;
}

async function trackDispatchJob(jobId, timeoutMs = 20000) {
  const deadline = Date.now() + timeoutMs;
  let delayMs = 400;
  while (Date.now() < deadline) {
    await new Promise((r) => setTimeout(r, delayMs));
    delayMs = Math.min(delayMs * 2, 2000);
    try {
      await load();
      const job = (state.jobs || []).find((j) => j.id === jobId);
      if (job && (job.status === "done" || job.status === "failed" || job.status === "delivery_failed")) {
        return job;
      }
    } catch {}
  }
  return null;
}

// Optimistic manual-completion overlay. load() wholesale-replaces `state`,
// so a one-shot mutation would flash green for ~0.2s and then revert until
// the echo lands. Instead the intent is recorded here and re-applied to
// every freshly fetched state inside load(), until the dispatch job
// settles and the overlay is cleared.
const optimisticManualToggles = new Map(); // siteName -> {done, until}

// Optimistic delete overlay: the site is hidden from the task list the
// moment the delete command is accepted, mirroring the manual-completion
// optimistic flip. If the node job fails, the entry is removed from the
// overlay so the replica card reappears (same revert contract).
const optimisticDeletedSites = new Set();

function applyOptimisticDeletes() {
  if (!optimisticDeletedSites.size) return;
  state.tasks = (state.tasks || []).filter((t) => !optimisticDeletedSites.has(t.name));
}

function optimisticDeleteTask(siteName, ttlMs = 60000) {
  optimisticDeletedSites.add(siteName);
  applyOptimisticDeletes();
  render();
}

function clearOptimisticDelete(siteName) {
  optimisticDeletedSites.delete(siteName);
}

function applyOptimisticToggles() {
  const now = Date.now();
  for (const [siteName, toggle] of optimisticManualToggles) {
    if (now > toggle.until) {
      optimisticManualToggles.delete(siteName);
      continue;
    }
    const task = (state.tasks || []).find((t) => t.name === siteName);
    if (!task) continue;
    task.status = toggle.done ? "done" : "pending";
    task.last_reason = toggle.done ? "manual_confirmed" : "manual_reverted";
  }
}

function optimisticToggleTask(siteName, done, ttlMs = 25000) {
  optimisticManualToggles.set(siteName, { done, until: Date.now() + ttlMs });
  applyOptimisticToggles();
  render();
}

function clearOptimisticToggle(siteName) {
  optimisticManualToggles.delete(siteName);
}

async function markTaskManuallyComplete(siteName, clickedBtn = null) {
  let originalHtml = "";
  if (clickedBtn) {
    originalHtml = clickedBtn.innerHTML;
    clickedBtn.disabled = true;
    clickedBtn.innerHTML = `${uiIcon("loader", { size: 12, className: "spin" })} 标记中...`;
  }
  try {
    showToast(`正在确认并提交「${siteName}」打卡状态...`, "info");
    const today = getTodayString();
    const res = await api("/api/tasks/complete", { name: siteName, day: today });
    if (res.queued && res.mode === "remote") {
      // Dispatch mode: the command is pushed to the executor node. The panel
      // echoes the write locally the moment the node reports done, so the
      // card flips within ~1s; the node's scp DB sync later confirms it.
      const wasDone = isDoneTask((state.tasks || []).find((t) => t.name === siteName) || {});
      optimisticToggleTask(siteName, !wasDone);
      showToast(`已发布手动完成指令至节点 ${res.node || "mac"}（作业 #${res.job_id}），正在等待执行回显...`, "info");
      try {
        await load();
        const settled = await trackDispatchJob(res.job_id, 20000);
        if (settled && settled.status === "done") {
          showToast(`站点「${siteName}」已由节点 ${res.node || "mac"} 执行完成。`, "success");
        } else if (settled) {
          optimisticToggleTask(siteName, wasDone);
          showToast(`节点 ${res.node || "mac"} 执行失败（作业 #${res.job_id}）：${settled.message || settled.status}`, "error");
        } else {
          showToast(`作业 #${res.job_id} 仍在节点执行中，结果稍后会显示在卡片上。`, "info");
        }
      } finally {
        // Terminal or timed out: let the authoritative replica state show.
        clearOptimisticToggle(siteName);
      }
      return;
    }
    if (res.ok) {
      const reverted = res.status === "pending" || res.action === "revert";
      showToast(reverted
        ? `站点「${siteName}」已取消打卡，恢复为未打卡状态。`
        : `站点「${siteName}」已成功标记为完成！`, reverted ? "info" : "success");
      if (res.propagated === false) {
        showToast(`看板已记录，但同步到执行节点失败——下次 DB 同步可能回退，请联系维护者。`, "error");
      }
      await load();
      if ($("#site-drawer-panel")?.classList.contains("is-open") && $("#site-drawer-title")?.textContent === siteName) {
        openSiteDetailDrawer(siteName);
      }
    }
  } catch (err) {
    showToast(`标记完成失败: ${err.message}`, "error");
  } finally {
    if (clickedBtn) {
      clickedBtn.disabled = false;
      clickedBtn.innerHTML = originalHtml;
    }
  }
}

async function triggerRun(sites, clickedBtn = null) {
  let originalHtml = "";
  if (clickedBtn) {
    clickedBtn.disabled = true;
    originalHtml = clickedBtn.innerHTML;
    clickedBtn.innerHTML = `${uiIcon("loader", { size: 12, className: "spin" })} 启动中...`;
  }
  try {
    updateServerStatus("busy");
    const data = await api("/api/run", { sites });
    if (data.mode === "remote") {
      // Multi-node: a mixed selection fans out into per-node jobs.
      const jobs = data.jobs || [{ job_id: data.job_id, node: data.node }];
      const summary = jobs.map((j) => `#${j.job_id}→${j.node}`).join("、");
      showToast(`作业 ${summary} 已直推对应节点执行...`, "success");
    } else {
      showToast(`作业 #${data.job_id} 已入队执行...`, "success");
    }
    scheduleNextLoad(300);
  } catch (error) {
    showToast(`触发失败：${error.message}`, "error");
  } finally {
    if (clickedBtn) {
      clickedBtn.disabled = false;
      clickedBtn.innerHTML = originalHtml;
    }
  }
}

$("#global-refresh-btn")?.addEventListener("click", () => {
  showToast("正在刷新数据...");
  load();
});

$("#global-run-all-btn")?.addEventListener("click", async (e) => {
  const confirmed = await showConfirm({
    title: "批量自动签到确认",
    message: "确定立即触发全量待办站点的自动签到批次？",
    confirmText: "立即开始",
    cancelText: "取消",
    danger: false,
    icon: "zap",
  });
  if (confirmed) triggerRun([], e.currentTarget);
});

/* ==========================================================================
   Batch Config Form & Operations
   ========================================================================== */

async function loadBatchConfig() {
  try {
    const res = await api("/api/config", null, "GET");
    if (!res || !res.configs) return;
    const cfgs = res.configs;
    const form = $("#batch-config-form");
    if (!form) return;

    if (form.elements["schedule_cron_time"]) form.elements["schedule_cron_time"].value = cfgs.schedule_cron_time || "08:10";
    if (form.elements["batch_timeout_s"]) form.elements["batch_timeout_s"].value = cfgs.batch_timeout_s || "2400";
    if (form.elements["site_timeout_s"]) form.elements["site_timeout_s"].value = cfgs.site_timeout_s || "60";
    if (form.elements["sso_timeout_s"]) form.elements["sso_timeout_s"].value = cfgs.sso_timeout_s || "30";
    if (form.elements["cf_wait_s"]) form.elements["cf_wait_s"].value = cfgs.cf_wait_s || "30";
    if (form.elements["connect_retries"]) form.elements["connect_retries"].value = cfgs.connect_retries || "2";

    if (form.elements["ai_inspector_enabled"]) form.elements["ai_inspector_enabled"].value = String(cfgs.ai_inspector_enabled) === "true" ? "true" : "false";
    if (form.elements["ai_inspector_policy"]) form.elements["ai_inspector_policy"].value = cfgs.ai_inspector_policy || "on_failure";
    if (form.elements["ai_inspector_base_url"]) form.elements["ai_inspector_base_url"].value = cfgs.ai_inspector_base_url || "";
    if (form.elements["ai_inspector_api_key"]) form.elements["ai_inspector_api_key"].value = cfgs.ai_inspector_api_key || "";
    if (form.elements["ai_inspector_model"]) form.elements["ai_inspector_model"].value = cfgs.ai_inspector_model || "gpt-4o-mini";
    if (form.elements["ai_inspector_fallback_enabled"]) form.elements["ai_inspector_fallback_enabled"].value = String(cfgs.ai_inspector_fallback_enabled) === "true" ? "true" : "false";
    if (form.elements["ai_inspector_fallback_base_url"]) form.elements["ai_inspector_fallback_base_url"].value = cfgs.ai_inspector_fallback_base_url || "";
    if (form.elements["ai_inspector_fallback_api_key"]) form.elements["ai_inspector_fallback_api_key"].value = cfgs.ai_inspector_fallback_api_key || "";
    if (form.elements["ai_inspector_fallback_model"]) form.elements["ai_inspector_fallback_model"].value = cfgs.ai_inspector_fallback_model || "gpt-4o-mini";
    if (form.elements["ai_auto_retry_enabled"]) form.elements["ai_auto_retry_enabled"].value = String(cfgs.ai_auto_retry_enabled) === "false" ? "false" : "true";
    if (form.elements["ai_auto_retry_max"]) form.elements["ai_auto_retry_max"].value = cfgs.ai_auto_retry_max || "3";

    if (form.elements["tg_notify_enabled"]) form.elements["tg_notify_enabled"].value = String(cfgs.tg_notify_enabled) === "false" ? "false" : "true";
    if (form.elements["tg_notify_policy"]) form.elements["tg_notify_policy"].value = cfgs.tg_notify_policy || "all";
    if (form.elements["tg_bot_token"]) form.elements["tg_bot_token"].value = cfgs.tg_bot_token || "";
    if (form.elements["tg_chat_id"]) form.elements["tg_chat_id"].value = cfgs.tg_chat_id || "";
  } catch (err) {
    console.error("loadBatchConfig failed:", err);
  }
}

$("#batch-config-form")?.addEventListener("submit", async (e) => {
  e.preventDefault();
  const form = e.target;
  const saveBtn = $("#cfg-save-all-btn");
  const origHtml = saveBtn ? saveBtn.innerHTML : "";
  if (saveBtn) {
    saveBtn.disabled = true;
    saveBtn.innerHTML = `${uiIcon("loader", { size: 14, className: "spin" })} 正在保存并应用...`;
  }

  const formData = new FormData(form);
  const payload = {};
  for (const [k, v] of formData.entries()) {
    payload[k] = v;
  }

  try {
    const res = await api("/api/config/update", { configs: payload });
    if (res.ok) {
      if (res.queued && res.mode === "remote") {
        // Runtime configs are consumed by the runner on the executor node.
        showToast(`已发布配置更新指令至节点 ${res.node || "mac"}（作业 #${res.job_id}），正在等待执行...`, "info");
        const settled = await trackDispatchJob(res.job_id, 20000);
        if (settled && settled.status === "done") {
          showToast("批次调度与全局配置已在节点生效！", "success");
        } else if (settled) {
          showToast(`节点更新配置失败（作业 #${res.job_id}）：${settled.message || settled.status}`, "error");
        } else {
          showToast(`作业 #${res.job_id} 仍在执行，配置稍后生效。`, "info");
        }
      } else {
        showToast("批次调度与全局配置已成功保存！", "success");
      }
      await loadBatchConfig();
    }
  } catch (err) {
    showToast(`保存配置失败: ${err.message}`, "error");
  } finally {
    if (saveBtn) {
      saveBtn.disabled = false;
      saveBtn.innerHTML = origHtml;
    }
  }
});

$("#cfg-reset-btn")?.addEventListener("click", async () => {
  showToast("正在重新拉取最新系统配置...", "info");
  await loadBatchConfig();
  showToast("已刷新为数据库最新配置！", "success");
});

$("#cfg-test-tg-btn")?.addEventListener("click", async () => {
  const form = $("#batch-config-form");
  const btn = $("#cfg-test-tg-btn");
  const token = form?.elements["tg_bot_token"]?.value?.trim() || "";
  const chatId = form?.elements["tg_chat_id"]?.value?.trim() || "";

  if (!token || !chatId) {
    showToast("请先填写 TG Bot Token 与 Chat ID", "error");
    return;
  }

  const origHtml = btn.innerHTML;
  btn.disabled = true;
  btn.innerHTML = `${uiIcon("loader", { size: 13, className: "spin" })} 正在向 Telegram 推送测试...`;

  try {
    const res = await api("/api/notify/test", { tg_bot_token: token, tg_chat_id: chatId });
    if (res.ok) {
      showToast("🎉 Telegram 测试通知已成功送达！请前往 TG 查收", "success");
    }
  } catch (err) {
    showToast(`测试推送失败: ${err.message}`, "error");
  } finally {
    btn.disabled = false;
    btn.innerHTML = origHtml;
  }
});

$("#cfg-toggle-ai-key-btn")?.addEventListener("click", () => {
  const input = $("#cfg-ai-inspector-api-key");
  const btn = $("#cfg-toggle-ai-key-btn");
  if (!input) return;
  if (input.type === "password") {
    input.type = "text";
    if (btn) btn.innerHTML = uiIcon("eye-off", { size: 13 });
  } else {
    input.type = "password";
    if (btn) btn.innerHTML = uiIcon("eye", { size: 13 });
  }
});

$("#cfg-test-ai-btn")?.addEventListener("click", async () => {
  const form = $("#batch-config-form");
  const btn = $("#cfg-test-ai-btn");
  const resultSpan = $("#cfg-ai-test-result");
  const baseUrl = form?.elements["ai_inspector_base_url"]?.value?.trim() || "";
  const apiKey = form?.elements["ai_inspector_api_key"]?.value?.trim() || "";
  const model = form?.elements["ai_inspector_model"]?.value?.trim() || "gpt-4o-mini";

  if (!baseUrl) {
    showToast("请先填写 AI API Base URL 端点", "error");
    if (resultSpan) {
      resultSpan.className = "text-xs text-danger";
      resultSpan.textContent = "Base URL 不能为空";
    }
    return;
  }
  if (!apiKey) {
    showToast("请先填写 AI API Key", "error");
    if (resultSpan) {
      resultSpan.className = "text-xs text-danger";
      resultSpan.textContent = "API Key 不能为空";
    }
    return;
  }

  const origHtml = btn ? btn.innerHTML : "";
  if (btn) {
    btn.disabled = true;
    btn.innerHTML = `${uiIcon("loader", { size: 13, className: "spin" })} 正在测试 AI 模型连通性...`;
  }
  if (resultSpan) {
    resultSpan.className = "text-xs text-muted";
    resultSpan.textContent = "正在握手并测试模型生成...";
  }

  try {
    const res = await api("/api/ai/test", {
      ai_inspector_base_url: baseUrl,
      ai_inspector_api_key: apiKey,
      ai_inspector_model: model,
    });
    if (res.ok) {
      showToast(`🎉 AI 模型连通性测试成功 (${res.latency_ms}ms)！`, "success");
      if (resultSpan) {
        resultSpan.className = "text-xs text-success font-mono";
        resultSpan.textContent = `✅ 连通成功 (${res.latency_ms}ms) · 响应: "${res.sample_reply}"`;
      }
    }
  } catch (err) {
    showToast(`AI 连通性测试失败: ${err.message}`, "error");
    if (resultSpan) {
      resultSpan.className = "text-xs text-danger font-mono";
      resultSpan.textContent = `❌ 失败: ${err.message}`;
    }
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.innerHTML = origHtml;
    }
  }
});

$("#cfg-toggle-ai-fallback-key-btn")?.addEventListener("click", () => {
  const input = $("#cfg-ai-inspector-fallback-api-key");
  const btn = $("#cfg-toggle-ai-fallback-key-btn");
  if (!input) return;
  if (input.type === "password") {
    input.type = "text";
    if (btn) btn.innerHTML = uiIcon("eye-off", { size: 13 });
  } else {
    input.type = "password";
    if (btn) btn.innerHTML = uiIcon("eye", { size: 13 });
  }
});

$("#cfg-test-ai-fallback-btn")?.addEventListener("click", async () => {
  const form = $("#batch-config-form");
  const btn = $("#cfg-test-ai-fallback-btn");
  const resultSpan = $("#cfg-ai-fallback-test-result");
  const baseUrl = form?.elements["ai_inspector_fallback_base_url"]?.value?.trim() || "";
  const apiKey = form?.elements["ai_inspector_fallback_api_key"]?.value?.trim() || "";
  const model = form?.elements["ai_inspector_fallback_model"]?.value?.trim() || "gpt-4o-mini";

  if (!baseUrl) {
    showToast("请先填写备用渠道 Base URL 端点", "error");
    if (resultSpan) {
      resultSpan.className = "text-xs text-danger";
      resultSpan.textContent = "备用 Base URL 不能为空";
    }
    return;
  }
  if (!apiKey) {
    showToast("请先填写备用渠道 API Key", "error");
    if (resultSpan) {
      resultSpan.className = "text-xs text-danger";
      resultSpan.textContent = "备用 API Key 不能为空";
    }
    return;
  }

  const origHtml = btn ? btn.innerHTML : "";
  if (btn) {
    btn.disabled = true;
    btn.innerHTML = `${uiIcon("loader", { size: 13, className: "spin" })} 正在测试备用渠道...`;
  }
  if (resultSpan) {
    resultSpan.className = "text-xs text-muted";
    resultSpan.textContent = "正在握手并测试备用模型...";
  }

  try {
    const res = await api("/api/ai/test", {
      channel_name: "Fallback 备用渠道",
      base_url: baseUrl,
      api_key: apiKey,
      model: model,
    });
    if (res.ok) {
      showToast(`🎉 备用渠道连通性测试成功 (${res.latency_ms}ms)！`, "success");
      if (resultSpan) {
        resultSpan.className = "text-xs text-success font-mono";
        resultSpan.textContent = `✅ 连通成功 (${res.latency_ms}ms) · 响应: "${res.sample_reply}"`;
      }
    }
  } catch (err) {
    showToast(`备用渠道测试失败: ${err.message}`, "error");
    if (resultSpan) {
      resultSpan.className = "text-xs text-danger font-mono";
      resultSpan.textContent = `❌ 失败: ${err.message}`;
    }
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.innerHTML = origHtml;
    }
  }
});


const handleTasksSearch = debounce((val) => {
  searchQuery = val.trim();
  render("tasks");
}, 120);

$("#tasks-search-input")?.addEventListener("input", (e) => {
  handleTasksSearch(e.target.value);
});

$("#tasks-sort-select")?.addEventListener("change", (e) => {
  currentSort = e.target.value;
  render("tasks");
});

const handleManualSearch = debounce((val) => {
  manualSearchQuery = val.trim();
  render("manual");
}, 120);

$("#manual-search-input")?.addEventListener("input", (e) => {
  handleManualSearch(e.target.value);
});

$("#manual-filter-select")?.addEventListener("change", (e) => {
  manualStatusFilter = e.target.value;
  render("manual");
});

$("#manual-open-all-pending-btn")?.addEventListener("click", async () => {
  const { all } = getManualTasks();
  const pendingManuals = all.filter((t) => t.status === "pending" && t.url && (t.url.startsWith("http://") || t.url.startsWith("https://")));
  if (!pendingManuals.length) {
    showToast("当前暂无待办的人工签到站点（或站点未配置有效 URL）");
    return;
  }
  const confirmed = await showConfirm({
    title: "一键打开人工签到",
    message: `确定在浏览器新标签页中一键打开全部 ${pendingManuals.length} 个待办人工签到站点？`,
    confirmText: "全部打开",
    cancelText: "取消",
    danger: false,
    icon: "external-link",
  });
  if (!confirmed) return;
  pendingManuals.forEach((t) => {
    window.open(t.url, "_blank", "noopener,noreferrer");
  });
  showToast(`已在新标签页打开 ${pendingManuals.length} 个待办站点，签到完成后请点击「标记完成」`);
});

// parseChipValue / stripCountSuffix 定义在文件顶部（esc 之后）：
// prompt-chips 组件高亮与三处 chip select 解析共用同一往返契约。

const filterChips = $("#tasks-filter-chips");
if (filterChips) {
  filterChips.addEventListener("select", (e) => {
    currentFilter = parseChipValue(e.detail);
    render("tasks");
  });
}

const nodeFilterChips = $("#tasks-node-filter-chips");
if (nodeFilterChips) {
  nodeFilterChips.addEventListener("select", (e) => {
    currentNodeFilter = parseChipValue(e.detail);
    render("tasks");
  });
}

const manualFilterChips = $("#manual-filter-chips");
if (manualFilterChips) {
  manualFilterChips.addEventListener("select", (e) => {
    const clean = parseChipValue(e.detail);
    if (clean === "待办") {
      manualStatusFilter = "pending";
    } else if (clean === "已完成") {
      manualStatusFilter = "done";
    } else {
      manualStatusFilter = "all";
    }
    const select = $("#manual-filter-select");
    if (select) select.value = manualStatusFilter;
    render("manual");
  });
}

$("#tasks-add-site-quick-btn")?.addEventListener("click", () => {
  switchView("site-manage");
});

// Init new site form tag picker when switching to site-manage or on reset
function initNewSiteTagsPicker() {
  const form = $("#new-site-manage-form");
  if (!form) return;
  form._tagsPicker = initTagsPicker(
    "#new-site-tags-checkboxes",
    "#new-site-tags",
    "#new-site-custom-tag-input",
    "#new-site-add-tag-btn",
    ""
  );
}

$("#new-site-checkin-mode")?.addEventListener("change", (e) => {
  if (e.target.value === "auto") {
    const form = $("#new-site-manage-form");
    form?._tagsPicker?.removeTag("manual");
  }
});

$("#new-site-manage-form")?.addEventListener("reset", () => {
  setTimeout(initNewSiteTagsPicker, 10);
});

$("#new-site-manage-form")?.addEventListener("submit", async (event) => {
  event.preventDefault();
  const submitBtn = event.target.querySelector('button[type="submit"]');
  const originalHtml = submitBtn ? submitBtn.innerHTML : "";
  if (submitBtn) {
    submitBtn.disabled = true;
    submitBtn.innerHTML = `<ui-icon name="loader" size="13" class="spin"></ui-icon> 正在保存并注册...`;
  }
  try {
    const formData = new FormData(event.target);
    const formObj = Object.fromEntries(formData);
    if (formObj.checkin_mode === "auto") {
      const cleanTags = (formObj.tags || "")
        .split(",")
        .map((s) => s.trim())
        .filter((s) => s && s.toLowerCase() !== "manual")
        .join(",");
      formObj.tags = cleanTags;
    }
    const addRes = await api("/api/tasks", formObj);
    event.target.reset();
    initNewSiteTagsPicker();
    await load();
    if (addRes.queued && addRes.mode === "remote") {
      // Dispatch mode: the node owning the authoritative DB creates the
      // site row; it appears in the panel after the node's DB sync.
      showToast(`已发布新增站点指令至节点 ${addRes.node || "mac"}（作业 #${addRes.job_id}），正在等待执行...`, "info");
      const settled = await trackDispatchJob(addRes.job_id, 20000);
      if (settled && settled.status === "done") {
        showToast(`站点「${formObj.name}」已在节点创建并同步至看板！`, "success");
      } else if (settled) {
        showToast(`节点创建站点失败（作业 #${addRes.job_id}）：${settled.message || settled.status}`, "error");
      } else {
        showToast(`作业 #${addRes.job_id} 仍在执行，站点稍后会出现在列表。`, "info");
      }
    } else {
      showToast(`站点「${formObj.name}」已成功配置并保存到今日待办！`, "success");
    }
    if (formObj.checkin_mode === "manual") {
      switchView("manual");
    } else {
      switchView("tasks");
    }
  } catch (error) {
    showToast(`保存失败: ${error.message}`, "error");
  } finally {
    if (submitBtn) {
      submitBtn.disabled = false;
      submitBtn.innerHTML = originalHtml;
    }
  }
});

const credKindSelect = $("#cred-kind");
const credAccountRow = $("#cred-account-row");
const credAccountInput = $("#cred-account");
const credSecretLabel = $("#cred-secret-label");
const credSecretInput = $("#cred-secret");

const updateMainCredKindUi = () => {
  if (!credKindSelect) return;
  applyCredentialKindRules({
    kind: credKindSelect.value,
    accountRow: credAccountRow,
    accountInput: credAccountInput,
    secretLabel: credSecretLabel,
    secretInput: credSecretInput,
    storageDesc: "macOS Keychain",
  });
};
if (credKindSelect) {
  credKindSelect.addEventListener("change", updateMainCredKindUi);
  updateMainCredKindUi();
}

$("#credential-form")?.addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    const formData = new FormData(event.target);
    const formObj = Object.fromEntries(formData);
    if (formObj.kind === "password") {
      const account = (formObj.account || "").trim();
      const secret = (formObj.secret || "").trim();
      if (!account) {
        showToast("请输入账号/用户名");
        return;
      }
      formObj.secret = JSON.stringify({ account, password: secret });
      if (!formObj.label) formObj.label = account;
    }
    delete formObj.account;
    const credRes = await api("/api/credentials", formObj);
    event.target.reset();
    updateMainCredKindUi();
    await load();
    if (credRes.queued && credRes.mode === "remote") {
      showToast(`已发布凭据保存指令至节点 ${credRes.node || "mac"}（作业 #${credRes.job_id}），正在等待执行...`, "info");
      const settled = await trackDispatchJob(credRes.job_id, 20000);
      if (settled && settled.status === "done") {
        showToast("凭据已保存到节点 Keychain", "success");
      } else if (settled) {
        showToast(`节点保存凭据失败（作业 #${credRes.job_id}）：${settled.message || settled.status}`, "error");
      } else {
        showToast(`作业 #${credRes.job_id} 仍在执行，凭据稍后生效。`, "info");
      }
    } else {
      showToast("凭据已安全保存到 Keychain");
    }
  } catch (error) { showToast(error.message); }
});

/* ==========================================================================
   Token Gate Auth
   ========================================================================== */

function showTokenGate() {
  const overlay = $("#token-gate-overlay");
  if (overlay) overlay.classList.add("is-visible");
  const input = $("#token-input");
  if (input) { input.value = ""; input.focus(); }
  const err = $("#token-error");
  if (err) err.classList.remove("is-visible");
}

function hideTokenGate() {
  const overlay = $("#token-gate-overlay");
  if (overlay) overlay.classList.remove("is-visible");
}

$("#token-submit-btn")?.addEventListener("click", async () => {
  const password = $("#token-input").value.trim();
  if (!password) return;
  try {
    const resp = await fetch(apiUrl("/api/state"), {
      cache: "no-store",
      headers: { "X-DailyCheckin-Password": password },
    });
    if (resp.ok) {
      localStorage.setItem(SESSION_KEY, password);
      hideTokenGate();
      await load();
      showToast("控制台已解锁");
    } else {
      const err = $("#token-error");
      err.classList.add("is-visible");
      err.textContent = "访问密码错误";
    }
  } catch {
    const err = $("#token-error");
    err.classList.add("is-visible");
    err.textContent = "无法连接后端 API，请确认 8765 端口已启动";
  }
});

$("#token-input")?.addEventListener("keydown", (e) => {
  if (e.key === "Enter") $("#token-submit-btn").click();
});

// Listen to Hash Changes dynamically
window.addEventListener("hashchange", () => {
  const hash = window.location.hash.replace(/^#\/?/, "");
  if (hash && VIEW_TITLES[hash] && activeView !== hash) {
    switchView(hash);
  }
});

// Initialize Route from Hash on Page Load
const initHash = window.location.hash.replace(/^#\/?/, "");
if (initHash && VIEW_TITLES[initHash]) switchView(initHash);

// Boot Application Directly (Password gate is bypassed for personal local use)
load().then(() => {
  if (activeView === "site-manage") {
    initNewSiteTagsPicker();
  }
}).catch((error) => {
  console.log("Initial state load:", error.message);
});
