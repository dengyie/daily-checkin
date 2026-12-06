"""Phase 1 modular architecture & facade synchronization regression tests."""
from __future__ import annotations

import importlib
import os
import unittest
from pathlib import Path
from unittest import mock

import checkin_core.web as web_mod
from checkin_core.web_support import executor as web_exec
from checkin_core.web_support import replicas as web_replicas
from checkin_core.web_support import security as web_security
from tests._support import ROOT, TARGET, CleanEnvMixin, load_mod, runner_source


class TestPhase1ModularArchitecture(CleanEnvMixin, unittest.TestCase):
    def test_runner_facade_is_thin_and_exposes_core_symbols(self):
        lines = TARGET.read_text(encoding="utf-8").splitlines()
        self.assertLess(len(lines), 150, f"stealth_checkin_runner.py should stay < 150 lines, got {len(lines)}")
        m = load_mod()
        for attr in (
            "run", "legacy_checkin_on_page", "checkin_on_page",
            "resolve_site", "discover_cdp_endpoint", "ensure_shared_cdp_endpoint",
            "SITE_ADAPTERS", "cdp_launch", "CheckinResult", "SiteAdapter",
        ):
            self.assertTrue(hasattr(m, attr), f"facade missing attribute {attr}")

    def test_all_checkin_runner_submodules_import_cleanly(self):
        from checkin_runner import _runtime
        self.assertGreaterEqual(len(_runtime.SUBMODULE_NAMES), 18)
        for mod_name in _runtime.SUBMODULE_NAMES:
            mod = importlib.import_module(mod_name)
            self.assertIsNotNone(mod)

    def test_runner_source_combines_facade_and_submodules(self):
        src = runner_source()
        self.assertIn("async def run(", src)
        self.assertIn("async def legacy_checkin_on_page(", src)
        self.assertIn("def discover_cdp_endpoint(", src)

    def test_facade_monkeypatch_syncs_and_restores_across_submodules(self):
        import checkin_runner.cdp as cdp_mod
        import checkin_runner.config as cfg_mod

        m = load_mod(force=True)
        orig = cfg_mod.CDP_HTTP
        with mock.patch.object(m, "CDP_HTTP", "http://127.0.0.1:19999"):
            self.assertEqual(cdp_mod.CDP_HTTP, "http://127.0.0.1:19999")
            self.assertEqual(cfg_mod.CDP_HTTP, "http://127.0.0.1:19999")
        self.assertEqual(cdp_mod.CDP_HTTP, orig)
        self.assertEqual(cfg_mod.CDP_HTTP, orig)

    def test_load_mod_force_refreshes_env_knobs_across_submodules(self):
        import checkin_runner.config as cfg_mod
        import checkin_runner.sso as sso_mod

        with mock.patch.dict(os.environ, {"SSO_TIMEOUT_S": "91", "CDP_HTTP": "http://127.0.0.1:9333"}):
            m = load_mod(force=True)
            self.assertEqual(m.SSO_TIMEOUT_S, 91.0)
            self.assertEqual(sso_mod.SSO_TIMEOUT_S, 91.0)
            self.assertEqual(cfg_mod.CDP_HTTP, "http://127.0.0.1:9333")
        # After exiting patch, CleanEnvMixin / force reload restores defaults
        m2 = load_mod(force=True)
        self.assertEqual(m2.SSO_TIMEOUT_S, 45.0)
        self.assertEqual(sso_mod.SSO_TIMEOUT_S, 45.0)
        self.assertEqual(cfg_mod.CDP_HTTP, "http://127.0.0.1:9222")

    def test_web_support_reexports_match_web_module_identity(self):
        self.assertIs(web_mod.JobExecutor, web_exec.JobExecutor)
        self.assertIs(web_mod.node_replicas, web_replicas.node_replicas)
        self.assertIs(web_mod._dedupe_tasks_by_owner, web_replicas._dedupe_tasks_by_owner)
        self.assertIs(web_mod._AuthRateLimiter, web_security._AuthRateLimiter)
        self.assertIs(web_mod._validate_ai_test_url, web_security._validate_ai_test_url)
        self.assertIs(web_mod.load_or_create_token, web_security.load_or_create_token)
        self.assertIs(web_mod.load_or_create_csrf, web_security.load_or_create_csrf)


if __name__ == "__main__":
    unittest.main()
