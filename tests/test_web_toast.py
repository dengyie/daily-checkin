"""Web toast & confirm dialog contract tests for compiled frontend + React sources.

Preserves strict CSP & behavioral invariants across the React 19 + Vite + awesome-ui build:
- Compiled `web/index.html` and `web/app.js` contain ZERO inline `style=` and ZERO inline `onclick="`.
- Result toasts (`success`/`error`) are sticky (`duration={0}`) with an 800ms post-show misfire guard.
- Info toasts auto-dismiss after 3500ms and pause on hover.
- Destructive actions (`removeSite`, `removeCredential`) pass through `showConfirm` (`ConfirmDialog`).
- Behavioral UI interactions are covered by real Vitest + Testing Library DOM tests in `frontend/src/__tests__/`.
"""
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class WebToastTests(unittest.TestCase):
    def setUp(self):
        self.app_js = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
        self.index_html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
        self.style_css = (ROOT / "web" / "style.css").read_text(encoding="utf-8")
        self.app_toasts = (
            ROOT / "frontend" / "src" / "components" / "AppToasts.tsx"
        ).read_text(encoding="utf-8")
        self.toast_stack = (
            ROOT / "frontend" / "src" / "components" / "ui" / "ToastStack.tsx"
        ).read_text(encoding="utf-8")
        self.app_context = (
            ROOT / "frontend" / "src" / "context" / "AppContext.tsx"
        ).read_text(encoding="utf-8")

    def test_no_inline_html_event_handlers_or_styles_in_web(self):
        """CSP zero-inline redline: compiled web assets contain zero inline style= or onclick=\" handlers."""
        for name, text in (("index.html", self.index_html), ("app.js", self.app_js)):
            self.assertNotIn('onclick="', text, f"Found onclick= in {name}")
            self.assertNotIn("style=", text, f"Found inline style= in {name}")

    def test_app_toasts_pointer_events_and_sticky_contract(self):
        """Toast container allows click-through when empty and keeps pointer-events-auto on active stacks."""
        self.assertIn("pointer-events-none", self.app_toasts)
        self.assertIn("pointer-events-auto", self.app_toasts)
        # Success/error result toasts are sticky (duration={0}); info/warning auto-dismiss at 3500ms
        self.assertIn("duration={0}", self.app_toasts)
        self.assertIn("duration={3500}", self.app_toasts)

    def test_toast_misfire_guard_and_hover_pause(self):
        """800ms post-show misfire guard in AppContext + hover-pause in awesome-ui ToastStack."""
        self.assertIn("now - target.createdAt < 800", self.app_context)
        self.assertIn("onMouseEnter", self.toast_stack)
        self.assertIn("onMouseLeave", self.toast_stack)
        self.assertIn('aria-label="Dismiss"', self.toast_stack)

    def test_confirm_dialog_and_destructive_guards(self):
        """Destructive actions (site delete & credential delete) must await showConfirm."""
        confirm_src = (
            ROOT / "frontend" / "src" / "components" / "ui" / "ConfirmDialog.tsx"
        ).read_text(encoding="utf-8")
        self.assertIn('role="dialog"', confirm_src)
        self.assertIn('aria-modal="true"', confirm_src)
        self.assertIn("Escape", confirm_src)
        self.assertIn("await showConfirm(", self.app_context)
        # Both removeSite and removeCredential must call showConfirm before API calls
        del_site_block = self.app_context.split("const removeSite =", 1)[1].split(
            "const removeCredential =", 1
        )[0]
        self.assertIn("showConfirm", del_site_block)
        self.assertIn("deleteSite(siteName)", del_site_block)
        del_cred_block = self.app_context.split("const removeCredential =", 1)[1].split(
            "const stats =", 1
        )[0]
        self.assertIn("showConfirm", del_cred_block)
        self.assertIn("deleteCredential(ref)", del_cred_block)


if __name__ == "__main__":
    unittest.main()
