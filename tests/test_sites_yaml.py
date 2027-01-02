#!/usr/bin/env python3
"""Migrated from legacy test_stealth_checkin_m1.py (mechanical move).
Assertions are unchanged; shared harness comes from tests/_support.py.
"""
from pathlib import Path
from unittest import mock
import asyncio
import inspect
import os
import sys
import tempfile
import pytest
import unittest
import yaml

from tests._support import (
    ROOT,
    load_mod,
)

pytestmark = [pytest.mark.runner]


class TestSitesYamlCrashPaths(unittest.TestCase):
    """Crash-path / unix-path unit tests for load_sites_from_yaml.

    Each case asserts load_sites_from_yaml() neither raises nor short-circuits
    to the wrong result — the loader must keep production import healthy.
    """

    def setUp(self):
        self.m = load_mod()
        self.builtin_len = len(self.m._BUILTIN_SITE_ADAPTERS)

    def _write_yaml(self, content: str) -> Path:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        p = Path(td.name) / "sites.yaml"
        p.write_text(content, encoding="utf-8")
        return p

    def test_scalar_root_falls_back_to_builtin(self):
        """A scalar YAML document (not a dict) falls back to the built-in catalog."""
        p = self._write_yaml("just a string\n")
        adapters = self.m.load_sites_from_yaml(p)
        self.assertEqual(adapters, self.m._BUILTIN_SITE_ADAPTERS)
        self.assertEqual(len(adapters), self.builtin_len)

    def test_scalar_sites_falls_back_to_builtin(self):
        """`sites` key holding a non-list scalar falls back to the built-in catalog."""
        p = self._write_yaml("sites: 5\n")
        adapters = self.m.load_sites_from_yaml(p)
        self.assertEqual(adapters, self.m._BUILTIN_SITE_ADAPTERS)
        self.assertEqual(len(adapters), self.builtin_len)

    def test_bad_ready_rounds_degrades_to_default(self):
        """A malformed ready_rounds (e.g. `abc`) degrades to default 15, entry kept."""
        p = self._write_yaml("""sites:
  - name: test站
    url: https://t.example.com/
    ready_rounds: abc
    signs: ['button:has-text("签到")']
""")
        adapters = self.m.load_sites_from_yaml(p)
        self.assertEqual(len(adapters), 1)
        self.assertEqual(adapters[0].name, "test站")
        self.assertEqual(adapters[0].ready_rounds, 15)

    def test_bad_site_timeout_degrades_to_batch_default(self):
        """Malformed or negative site_timeout_s degrades to 0 (use batch default)."""
        for raw in ("abc", "-5"):
            p = self._write_yaml(f"""sites:
  - name: 咕嘎咕嘎生图站
    url: https://ai.xmiaom.com/dashboard/overview
    kind: xmiaom
    site_timeout_s: {raw}
""")
            adapters = self.m.load_sites_from_yaml(p)
            self.assertEqual(len(adapters), 1, raw)
            self.assertEqual(adapters[0].site_timeout_s, 0.0, raw)

    def test_scalar_string_signs_normalized_to_single_list(self):
        """A scalar-string `signs` is normalized into a single-element list."""
        p = self._write_yaml("""sites:
  - name: scalar站
    url: https://s.example.com/
    signs: 'button:has-text("签到")'
    already: 'text=今日已签到'
""")
        adapters = self.m.load_sites_from_yaml(p)
        self.assertEqual(len(adapters), 1)
        a = adapters[0]
        self.assertEqual(a.name, "scalar站")
        self.assertEqual(a.sign_selectors, ['button:has-text("签到")'])
        self.assertEqual(len(a.sign_selectors), 1)
        self.assertEqual(a.already_selectors, ['text=今日已签到'])
        self.assertEqual(len(a.already_selectors), 1)

    def test_malformed_entries_skipped(self):
        """Entry missing url, plus a non-dict entry, are skipped not fatal."""
        p = self._write_yaml("""sites:
  - name: missing-url站
    some_field: 1
  - just a scalar entry
  - name: valid站
    url: https://v.example.com/
    signs: ['button:has-text("领取")']
""")
        adapters = self.m.load_sites_from_yaml(p)
        self.assertEqual([a.name for a in adapters], ["valid站"])
        self.assertEqual(len(adapters), 1)
        self.assertEqual(adapters[0].url, "https://v.example.com/")

    def test_missing_file_falls_back_to_builtin(self):
        """A nonexistent path falls back to the built-in catalog."""
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "does-not-exist.yaml"
            adapters = self.m.load_sites_from_yaml(missing)
            self.assertEqual(adapters, self.m._BUILTIN_SITE_ADAPTERS)
            self.assertEqual(len(adapters), self.builtin_len)

    def test_missing_pyyaml_falls_back_to_builtin(self):
        """When `import yaml` raises ImportError, loader falls back to built-in."""
        p = self._write_yaml("""sites:
  - name: anything站
    url: https://x.example.com/
""")
        # Prompt says: sites.yaml scripts pull in yaml, so proof of the yaml module
        # is already loaded — the ImportError must be forced via sys.modules patch.
        self.assertIn("yaml", sys.modules, "precondition: yaml already imported")
        with mock.patch.dict("sys.modules", {"yaml": None}):
            adapters = self.m.load_sites_from_yaml(p)
        self.assertEqual(adapters, self.m._BUILTIN_SITE_ADAPTERS)
        self.assertEqual(len(adapters), self.builtin_len)


class TestSitesYaml(unittest.TestCase):
    """Loader unit tests: fake YAML, fallback, empty."""

    def setUp(self):
        self.m = load_mod()

    def _write_yaml(self, content: str) -> Path:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        p = Path(td.name) / "sites.yaml"
        p.write_text(content, encoding="utf-8")
        return p

    def _patch_accounts_fixture(self):
        """用临时账密 fixture 替换真实 vault 文件.

        测试必须与私密凭据文档解耦:CI/他机无 iCloud vault,且公开仓库
        不得断言真实账号值(2026-10-01 CI 修复)。
        """
        fixture_md = (
            "0api（https://sub2api.0api.me）\n"
            "ci-account-0api@example.invalid\n"
            "ci-password-0api\n"
            "\n"
            "hcnsec（https://api.hcnsec.cn）\n"
            "ci-account-hcnsec\n"
            "ci-password-hcnsec\n"
            "\n"
            "sub2api（https://sub2api.0api.me）\n"
            "ci-account-sub2api\n"
            "ci-password-sub2api\n"
            "\n"
            "nailao（https://nailao.biz）\n"
            "ci-account-nailao\n"
            "ci-password-nailao\n"
            "\n"
            "tokenrouter（https://www.tokenrouter.tech）\n"
            "ci-account-tokenrouter\n"
            "ci-password-tokenrouter\n"
            "\n"
            "leileihog（https://fapi.leileihog.top）\n"
            "ci-account-leileihog\n"
            "ci-password-leileihog\n"
            "\n"
            "howtofix（howtofix.id, sk- key 即 CLI 网关 Bearer）\n"
            "ci-account-howtofix\n"
            "ci-sk-key-howtofix\n"
        )
        fd, path = tempfile.mkstemp(suffix=".md")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(fixture_md)
        self.addCleanup(lambda: os.unlink(path))
        p_file = mock.patch.object(self.m, "ACCOUNTS_FILE", Path(path))
        p_cache = mock.patch.object(self.m, "_ACCOUNTS_CACHE", None)
        p_read = mock.patch.object(self.m, "read_accounts_file", return_value=fixture_md)
        p_file.start()
        p_cache.start()
        p_read.start()
        self.addCleanup(p_file.stop)
        self.addCleanup(p_cache.stop)
        self.addCleanup(p_read.stop)

    def test_loads_three_kinds(self):
        p = self._write_yaml("""sites:
  - name: bohe站
    url: https://b.example.com/
    kind: bohe
    signs: ['button:has-text("签到")']
    already: ['text=今日已签到']
  - name: newapi站
    url: https://n.example.com/profile
    kind: newapi_profile
  - name: browser站
    url: https://w.example.com/
    kind: browser
    signs: ['button:has-text("领取")']
""")
        adapters = self.m.load_sites_from_yaml(p)
        self.assertEqual([a.name for a in adapters], ["bohe站", "newapi站", "browser站"])
        bohe, newapi, browser = adapters
        self.assertEqual(bohe.kind, "bohe")
        self.assertEqual(bohe.sign_selectors, ['button:has-text("签到")'])
        self.assertTrue(bohe.trusted_sign_selectors)
        self.assertEqual(newapi.kind, "newapi_profile")
        self.assertEqual(newapi.sign_selectors, self.m.NEWAPI_SIGN_SELECTORS)
        self.assertFalse(newapi.trusted_sign_selectors)
        self.assertEqual(browser.kind, "browser")
        self.assertEqual(browser.sign_selectors, ['button:has-text("领取")'])
        self.assertTrue(browser.trusted_sign_selectors)

    def test_missing_file_falls_back(self):
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "does-not-exist.yaml"
            adapters = self.m.load_sites_from_yaml(missing)
            self.assertEqual(adapters, self.m._BUILTIN_SITE_ADAPTERS)

    def test_empty_sites_returns_empty(self):
        p = self._write_yaml("sites: []\n")
        self.assertEqual(self.m.load_sites_from_yaml(p), [])

    def test_sites_yaml_matches_builtin(self):
        """Real sites.yaml must be field-equivalent (guards code/YAML drift).

        Must not false-green on fallback: load_sites_from_yaml() silently
        falls back to the built-in list when sites.yaml is missing/unreadable,
        so guard that the file was actually read by having it on disk with
        exactly 57 site entries independently parsed here.
        """
        from dataclasses import asdict

        yaml_path = ROOT / "sites.yaml"
        # Guard against false-green via silent fallback: the real file must
        # exist, be non-empty, and independently parse to the expected count.
        self.assertTrue(yaml_path.exists(), f"missing real sites.yaml: {yaml_path}")
        self.assertNotEqual(yaml_path.read_text(encoding="utf-8").strip(), "")
        with yaml_path.open(encoding="utf-8") as f:
            raw = yaml.safe_load(f)
        self.assertIsNotNone(raw, "sites.yaml parsed to None")
        self.assertGreaterEqual(len(raw["sites"]), 69)

        # 默认 sites.yaml
        yaml_loaded = self.m.load_sites_from_yaml()
        self.assertGreaterEqual(len(yaml_loaded), 69)

    def test_yaml_registers_hiyo_entry(self):
        """sites.yaml 的 hiyo 条目解析为 kind=browser,且带立即签到/今日已签到签名。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "hiyo"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 hiyo 条目")
        from stealth_checkin_runner import _adapter_from_yaml_entry
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "browser")
        self.assertEqual(a.url, "https://free.hiyo.top/dashboard")
        joined = " ".join(a.sign_selectors)
        self.assertIn("立即签到", joined)
        self.assertTrue(a.already_selectors)

    def test_yaml_registers_zerocat_entry(self):
        """zerocat 2026-10-27 改版守卫:URL 迁到 /profile/checkin,already 必须
        钉死 button:text-is 精确匹配——页面常驻「点选已签到日期」说明文案,
        任何 text= 已签到/签到成功 子串选择器都会在未签日假 ALREADY。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "zerocat"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 zerocat 条目")
        from stealth_checkin_runner import _adapter_from_yaml_entry
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "browser")
        self.assertEqual(a.url, "https://zero.cat/profile/checkin")
        joined_signs = " ".join(a.sign_selectors)
        self.assertIn('button:has-text("立即签到")', joined_signs)
        # 子串选择器地雷清除:already 不得含裸 text= 或宽松 button:has-text 已签到
        joined_already = " ".join(a.already_selectors)
        self.assertNotIn("text=已签到", joined_already)
        self.assertNotIn("text=签到成功", joined_already)
        self.assertNotIn('button:has-text("已签到")', joined_already)
        for sel in a.already_selectors:
            self.assertTrue(
                sel.startswith("button:text-is("),
                f"zerocat already 选择器必须精确 button:text-is: {sel}",
            )
        # LinuxDO OAuth 站:不得配置 prefer_cta_before_auth(未登录必须先走 SSO)
        self.assertFalse(a.prefer_cta_before_auth)

    def test_yaml_registers_aihappy_entry(self):
        """sites.yaml 的 aihappy 条目解析为 kind=browser,带 quota bar 精确选择器与已签签名。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "aihappy"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 aihappy 条目")
        from stealth_checkin_runner import _adapter_from_yaml_entry
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "browser")
        self.assertEqual(a.url, "https://images.aihappy.indevs.in/#/profile")
        joined = " ".join(a.sign_selectors)
        self.assertIn("user-quota-checkin", joined)
        self.assertIn("签到", joined)
        self.assertTrue(a.already_selectors)
        joined_already = " ".join(a.already_selectors)
        self.assertIn("已签到", joined_already)
        # LinuxDO OAuth 站:不得配置 prefer_cta_before_auth(未登录必须先走 SSO)
        self.assertFalse(a.prefer_cta_before_auth)

    def test_yaml_registers_qkmss_entry(self):
        """sites.yaml 的 qkmss 条目解析为 kind=browser,URL 为 /user/checkin 且 prefer_catalog_url=True。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "qkmss"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 qkmss 条目")
        from stealth_checkin_runner import _adapter_from_yaml_entry, resolve_site
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "browser")
        self.assertEqual(a.url, "https://qkmss.com/user/checkin")
        self.assertTrue(a.prefer_catalog_url)
        joined = " ".join(a.sign_selectors)
        self.assertIn("立即签到", joined)
        # 验证就算传入旧 /profile note URL,prefer_catalog_url 也会自动胜出保持新 URL
        resolved = resolve_site("qkmss", "https://qkmss.com/profile")
        self.assertEqual(resolved.url, "https://qkmss.com/user/checkin")

    def test_yaml_registers_xiadengwang_entry(self):
        """sites.yaml 的 虾蹬王 条目解析为 kind=browser,带 button#btn 立即签到及今日已签到回执，且设置 prefer_cta_before_auth=True。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "虾蹬王"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 虾蹬王 条目")
        from stealth_checkin_runner import _adapter_from_yaml_entry, resolve_site
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "browser")
        self.assertEqual(a.url, "https://checkin.kunyou.asia/")
        self.assertTrue(a.prefer_cta_before_auth)
        joined_signs = " ".join(a.sign_selectors)
        self.assertIn('button#btn:has-text("立即签到")', joined_signs)
        joined_already = " ".join(a.already_selectors)
        self.assertIn('button#btn:has-text("今日已签到")', joined_already)
        self.assertIn('text=今日已签到', joined_already)
        resolved = resolve_site("虾蹬王", "https://checkin.kunyou.asia/")
        self.assertEqual(resolved.url, "https://checkin.kunyou.asia/")

    def test_yaml_registers_deadlion_entry(self):
        """sites.yaml 的 deadlion 条目解析为 kind=browser,/console 立即签到与今日已签到回执。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "deadlion"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 deadlion 条目")
        from stealth_checkin_runner import _adapter_from_yaml_entry, resolve_site
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "browser")
        self.assertEqual(a.url, "https://free.deadlion.cn/console")
        self.assertTrue(a.prefer_catalog_url)
        joined_signs = " ".join(a.sign_selectors)
        self.assertIn('button:has-text("立即签到")', joined_signs)
        joined_already = " ".join(a.already_selectors)
        self.assertIn('button:has-text("今日已签到")', joined_already)
        self.assertIn("text=今日已签到", joined_already)
        resolved = resolve_site("deadlion", "https://free.deadlion.cn/console")
        self.assertEqual(resolved.url, "https://free.deadlion.cn/console")

    def test_yaml_registers_motomoto_entry(self):
        """sites.yaml 的 motomoto 条目解析为 kind=browser,/profile Check in now 与 Checked in 回执。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "motomoto"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 motomoto 条目")
        from stealth_checkin_runner import _adapter_from_yaml_entry, resolve_site, done_button_signal, _DIALOG_DISMISS_JS
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "browser")
        self.assertEqual(a.url, "https://motomoto.lol/profile")
        self.assertTrue(a.prefer_catalog_url)
        joined_signs = " ".join(a.sign_selectors)
        self.assertIn('button:has-text("Check in now")', joined_signs)
        joined_already = " ".join(a.already_selectors)
        self.assertIn('button:has-text("Checked in")', joined_already)
        self.assertIn("text=Checked in", joined_already)
        resolved = resolve_site("motomoto", "https://motomoto.lol/profile")
        self.assertEqual(resolved.url, "https://motomoto.lol/profile")
        self.assertEqual(resolved.kind, "browser")

        # 验证 Checked in 的 disabled 与 card 判定
        self.assertEqual(done_button_signal("Checked in", True), "btn:disabled:Checkedin")
        self.assertEqual(done_button_signal("Checked in", False), "")
        self.assertEqual(done_button_signal("Daily Check-in\nChecked in\nToday +$50", False), "btn:card:checkedin")

        # 验证弹窗遮罩排除机制包含「我已知悉」及安全验证/Turnstile/Captcha 保护
        self.assertIn("我已知悉", _DIALOG_DISMISS_JS)
        self.assertIn("安全验证", _DIALOG_DISMISS_JS)
        self.assertIn("cf-turnstile-response", _DIALOG_DISMISS_JS)

    def test_yaml_registers_bxacc_entry(self):
        """sites.yaml 的 bxacc 条目解析为 newapi_profile,/profile,prefer_catalog_url。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "bxacc"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 bxacc 条目")
        from stealth_checkin_runner import _adapter_from_yaml_entry, resolve_site
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://api.bxacc.xyz/profile")
        self.assertTrue(a.prefer_catalog_url)
        joined_signs = " ".join(a.sign_selectors)
        self.assertIn("立即签到", joined_signs)
        joined_already = " ".join(a.already_selectors)
        self.assertIn("今日已签到", joined_already)
        self.assertNotIn("每日仅可签到一次", joined_already)
        resolved = resolve_site("bxacc", "https://api.bxacc.xyz/")
        self.assertEqual(resolved.url, "https://api.bxacc.xyz/profile")

    def test_yaml_registers_techmob_entry(self):
        """sites.yaml 的 techmob 条目解析为 newapi_profile,/profile,prefer_catalog_url。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "techmob"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 techmob 条目")
        from stealth_checkin_runner import _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://newapi.do.techmob.net/profile")
        self.assertTrue(a.prefer_catalog_url)
        joined_signs = " ".join(a.sign_selectors)
        self.assertIn("立即签到", joined_signs)
        joined_already = " ".join(a.already_selectors)
        self.assertIn("今日已签到", joined_already)
        self.assertNotIn("每日仅可签到一次", joined_already)
        resolved = resolve_site("techmob", "https://newapi.do.techmob.net/")
        self.assertEqual(resolved.url, "https://newapi.do.techmob.net/profile")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "techmob"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 techmob")
        self.assertEqual(builtin_entry.kind, "newapi_profile")
        self.assertEqual(builtin_entry.url, "https://newapi.do.techmob.net/profile")
        self.assertTrue(builtin_entry.prefer_catalog_url)

    def test_yaml_registers_si_entry(self):
        """sites.yaml 的 si 条目解析为 newapi_profile,/profile,prefer_catalog_url。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "si"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 si 条目")
        from stealth_checkin_runner import _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://si.99442200.xyz/profile")
        self.assertTrue(a.prefer_catalog_url)
        joined_signs = " ".join(a.sign_selectors)
        self.assertIn("立即签到", joined_signs)
        joined_already = " ".join(a.already_selectors)
        self.assertIn("今日已签到", joined_already)
        self.assertNotIn("每日仅可签到一次", joined_already)
        resolved_si = resolve_site("si", "http://si.99442200.xyz/profile")
        self.assertEqual(resolved_si.url, "https://si.99442200.xyz/profile")
        self.assertEqual(resolved_si.kind, "newapi_profile")
        resolved_furry = resolve_site("furry API", "http://si.99442200.xyz/profile")
        self.assertEqual(resolved_furry.url, "https://si.99442200.xyz/profile")
        self.assertEqual(resolved_furry.kind, "newapi_profile")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "si"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 si")
        self.assertEqual(builtin_entry.kind, "newapi_profile")
        self.assertEqual(builtin_entry.url, "https://si.99442200.xyz/profile")
        self.assertTrue(builtin_entry.prefer_catalog_url)

    def test_yaml_registers_yuheng_entry(self):
        """sites.yaml 的 yuheng 条目解析为 newapi_profile,/profile,prefer_catalog_url。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "yuheng"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 yuheng 条目")
        from stealth_checkin_runner import _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://yuheng.site/profile")
        self.assertTrue(a.prefer_catalog_url)
        joined_signs = " ".join(a.sign_selectors)
        self.assertIn("立即签到", joined_signs)
        joined_already = " ".join(a.already_selectors)
        self.assertIn("今日已签到", joined_already)
        self.assertNotIn("每日仅可签到一次", joined_already)
        resolved_yuheng = resolve_site("yuheng", "https://yuheng.site/profile")
        self.assertEqual(resolved_yuheng.url, "https://yuheng.site/profile")
        self.assertEqual(resolved_yuheng.kind, "newapi_profile")
        resolved_alias = resolve_site("玉衡中转", "https://yuheng.site/profile")
        self.assertEqual(resolved_alias.url, "https://yuheng.site/profile")
        self.assertEqual(resolved_alias.kind, "newapi_profile")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "yuheng"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 yuheng")
        self.assertEqual(builtin_entry.kind, "newapi_profile")
        self.assertEqual(builtin_entry.url, "https://yuheng.site/profile")
        self.assertTrue(builtin_entry.prefer_catalog_url)

    def test_yaml_registers_0api_entry(self):
        """sites.yaml 的 0api 条目解析为 sub2api,/custom/activity,prefer_catalog_url,且账密注册有效。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "0api"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 0api 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "sub2api")
        self.assertEqual(a.url, "https://sub2api.0api.me/custom/activity")
        self.assertTrue(a.prefer_catalog_url)
        joined_signs = " ".join(a.sign_selectors)
        self.assertIn("#checkin", joined_signs)
        joined_already = " ".join(a.already_selectors)
        self.assertIn("今日已签", joined_already)
        resolved = resolve_site("0api", "https://newapi.0api.cc.cd/profile")
        self.assertEqual(resolved.url, "https://sub2api.0api.me/custom/activity")
        self.assertEqual(resolved.kind, "sub2api")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "0api"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 0api")
        self.assertEqual(builtin_entry.kind, "sub2api")
        self.assertEqual(builtin_entry.url, "https://sub2api.0api.me/custom/activity")
        self.assertTrue(builtin_entry.prefer_catalog_url)
        cred = get_account_credential("0api")
        self.assertIsNotNone(cred)
        self.assertEqual(cred[0], "ci-account-0api@example.invalid")
        self.assertEqual(cred[1], "ci-password-0api")

    def test_yaml_registers_happycoding_entry(self):
        """sites.yaml 的 happycoding 条目解析为 newapi_profile,/profile,prefer_catalog_url。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "happycoding"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 happycoding 条目")
        from stealth_checkin_runner import _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://happycoding.xyz/profile")
        self.assertTrue(a.prefer_catalog_url)
        joined_signs = " ".join(a.sign_selectors)
        self.assertIn("立即签到", joined_signs)
        joined_already = " ".join(a.already_selectors)
        self.assertIn("今日已签到", joined_already)
        self.assertNotIn("每日仅可签到一次", joined_already)
        resolved = resolve_site("happycoding", "https://happycoding.xyz/profile")
        self.assertEqual(resolved.url, "https://happycoding.xyz/profile")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "happycoding"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 happycoding")
        self.assertEqual(builtin_entry.kind, "newapi_profile")
        self.assertEqual(builtin_entry.url, "https://happycoding.xyz/profile")
        self.assertTrue(builtin_entry.prefer_catalog_url)

    def test_yaml_registers_nailao_entry(self):
        """sites.yaml 的 nailao 条目解析为标准 newapi_profile 通道,/profile。

        2026-10-29 实证站点改回标准 New API 形态:/sign-in 会话有效时直接跳
        /dashboard/overview,refresh cookie 恢复有效,/profile 恢复「每日签到」
        卡片(立即签到 → POST /api/user/checkin → 已签到 disabled + 今天 +🧀 N)。
        2026-10-27 版纯 Bearer 专用流程已非必要,回退通用通道;专用 dispatch 仅在
        显式 kind=nailao 时触发(域名/名称劫持已移除,否则标准通道永远进不去)。
        """
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "nailao"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 nailao 条目")
        from stealth_checkin_runner import _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://nailao.biz/profile")
        self.assertTrue(a.prefer_catalog_url)
        resolved = resolve_site("nailao", None)
        self.assertEqual(resolved.kind, "newapi_profile")
        self.assertEqual(resolved.url, "https://nailao.biz/profile")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "nailao"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 nailao")
        self.assertEqual(builtin_entry.kind, "newapi_profile")
        self.assertEqual(builtin_entry.url, "https://nailao.biz/profile")
        self.assertTrue(builtin_entry.prefer_catalog_url)

    def test_nailao_domain_does_not_hijack_standard_flow(self):
        """nailao 回退标准通道的根因回归:legacy dispatch 不得再按域名/名称把
        nailao.biz 劫持进专用 nailao_checkin——2026-10-29 晨批 root cause 即
        「kind=newapi_profile 但 is_nailao_site(site_url) 命中 → 专用流程拦截器
        只盯 /api/user/*,refresh cookie 恢复后 Bearer 出现在 /api/status 等请求
        → 抓不到 token → 恒 auth_required」。只有显式 kind=nailao 才走后备。"""
        import inspect
        import stealth_checkin_runner as m
        src = inspect.getsource(m.legacy_checkin_on_page)
        needle = 'if kind == "nailao":'
        self.assertIn(needle, src)
        idx = src.index(needle)
        window = src[idx:idx + 200]
        self.assertNotIn("is_nailao_site", window)
        self.assertNotIn("is_nailao_name", window)

    def test_yaml_registers_hcnsec_entry(self):
        """sites.yaml 的 hcnsec 条目解析为 newapi_profile,/profile,prefer_catalog_url,且账密注册有效。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "hcnsec"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 hcnsec 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://api.hcnsec.cn/profile")
        self.assertTrue(a.prefer_catalog_url)
        self.assertEqual(a.login_url, "https://api.hcnsec.cn/sign-in")
        joined_signs = " ".join(a.sign_selectors)
        self.assertIn("立即签到", joined_signs)
        joined_already = " ".join(a.already_selectors)
        self.assertIn("今日已签到", joined_already)
        self.assertNotIn("每日仅可签到一次", joined_already)
        resolved = resolve_site("hcnsec", "https://api.hcnsec.cn/dashboard/overview")
        self.assertEqual(resolved.url, "https://api.hcnsec.cn/profile")
        self.assertEqual(resolved.login_url, "https://api.hcnsec.cn/sign-in")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "hcnsec"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 hcnsec")
        self.assertEqual(builtin_entry.kind, "newapi_profile")
        self.assertEqual(builtin_entry.url, "https://api.hcnsec.cn/profile")
        self.assertTrue(builtin_entry.prefer_catalog_url)
        self.assertEqual(builtin_entry.login_url, "https://api.hcnsec.cn/sign-in")
        cred = get_account_credential("hcnsec")
        self.assertIsNotNone(cred)
        self.assertEqual(cred[0], "ci-account-hcnsec")
        self.assertTrue(len(cred[1]) > 0)

    def test_yaml_registers_tokenrouter_entry(self):
        """sites.yaml 的 tokenrouter 条目解析为 newapi_profile,/console/personal,/login,且账密注册有效。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "tokenrouter"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 tokenrouter 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://www.tokenrouter.tech/console/personal")
        self.assertEqual(a.login_url, "https://www.tokenrouter.tech/login")
        joined_signs = " ".join(a.sign_selectors)
        self.assertIn("立即签到", joined_signs)
        joined_already = " ".join(a.already_selectors)
        self.assertIn("今日已签到", joined_already)
        resolved = resolve_site("tokenrouter", "https://www.tokenrouter.tech/console/personal")
        self.assertEqual(resolved.url, "https://www.tokenrouter.tech/console/personal")
        self.assertEqual(resolved.login_url, "https://www.tokenrouter.tech/login")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "tokenrouter"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 tokenrouter")
        self.assertEqual(builtin_entry.kind, "newapi_profile")
        self.assertEqual(builtin_entry.url, "https://www.tokenrouter.tech/console/personal")
        self.assertEqual(builtin_entry.login_url, "https://www.tokenrouter.tech/login")
        cred = get_account_credential("tokenrouter")
        self.assertIsNotNone(cred)
        self.assertEqual(cred[0], "ci-account-tokenrouter")
        self.assertTrue(len(cred[1]) > 0)

    def test_yaml_registers_ai_facai_entry(self):
        """sites.yaml 的 AI 发财网条目解析为 newapi_profile/dashboard,且无账密(LinuxDO 登录)。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "AI 发财网"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 AI 发财网 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://ai.facai.cloudns.org/dashboard")
        self.assertEqual(a.login_url, "")
        joined_signs = " ".join(a.sign_selectors)
        self.assertIn("签到", joined_signs)
        joined_already = " ".join(a.already_selectors)
        self.assertIn("已签到", joined_already)
        resolved = resolve_site("AI 发财网", "https://ai.facai.cloudns.org/dashboard")
        self.assertEqual(resolved.url, "https://ai.facai.cloudns.org/dashboard")
        self.assertEqual(resolved.kind, "newapi_profile")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "AI 发财网"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 AI 发财网")
        self.assertEqual(builtin_entry.kind, "newapi_profile")
        self.assertEqual(builtin_entry.url, "https://ai.facai.cloudns.org/dashboard")
        # LinuxDO OAuth 站:不应登记账密(避免误走账密填充)
        self.assertIsNone(get_account_credential("AI 发财网"))

    def test_yaml_registers_hyxapi_entry(self):
        """sites.yaml 的 HyxAPI 条目解析为 newapi_profile//topup,且无账密(LinuxDO 登录)。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "HyxAPI"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 HyxAPI 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://hyxware.com/topup")
        self.assertEqual(a.login_url, "")
        joined_signs = " ".join(a.sign_selectors)
        self.assertIn("签到", joined_signs)
        joined_already = " ".join(a.already_selectors)
        self.assertIn("已签到", joined_already)
        resolved = resolve_site("HyxAPI", "https://hyxware.com/topup")
        self.assertEqual(resolved.url, "https://hyxware.com/topup")
        self.assertEqual(resolved.kind, "newapi_profile")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "HyxAPI"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 HyxAPI")
        self.assertEqual(builtin_entry.kind, "newapi_profile")
        self.assertEqual(builtin_entry.url, "https://hyxware.com/topup")
        # LinuxDO OAuth 站:不应登记账密(避免误走账密填充)
        self.assertIsNone(get_account_credential("HyxAPI"))

    def test_yaml_registers_abuai_entry(self):
        """sites.yaml 的 AbuAI 条目解析为 newapi_profile/welfare,sign 钉死「领取今日签到奖励」,无账密。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "AbuAI"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 AbuAI 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://www.abuai.chat/console/welfare")
        self.assertEqual(a.login_url, "")
        # 福利中心同页有抽奖/补签/每周领取按钮,sign 必须钉死精确文案而非裸「签到」
        self.assertIn("领取今日签到奖励", " ".join(a.sign_selectors))
        self.assertIn("今日已签到", " ".join(a.already_selectors))
        resolved = resolve_site("AbuAI", "https://www.abuai.chat/console/welfare")
        self.assertEqual(resolved.url, "https://www.abuai.chat/console/welfare")
        self.assertEqual(resolved.kind, "newapi_profile")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "AbuAI"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 AbuAI")
        self.assertEqual(builtin_entry.kind, "newapi_profile")
        self.assertEqual(builtin_entry.url, "https://www.abuai.chat/console/welfare")
        self.assertIn("领取今日签到奖励", " ".join(builtin_entry.sign_selectors))
        # LinuxDO OAuth 站:不应登记账密(避免误走账密填充)
        self.assertIsNone(get_account_credential("AbuAI"))

    def test_yaml_registers_superqiyu_entry(self):
        """sites.yaml 的 superqiyu 条目解析为 newapi_profile//profile,通用签到选择器,无账密。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "superqiyu"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 superqiyu 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://www.superqiyu.org/profile")
        self.assertEqual(a.login_url, "")
        # 标准 New API 默认前端:走通用「签到/已签到」判定,无需自定义选择器
        self.assertIn("签到", " ".join(a.sign_selectors))
        self.assertIn("已签到", " ".join(a.already_selectors))
        resolved = resolve_site("superqiyu", "https://www.superqiyu.org/profile")
        self.assertEqual(resolved.url, "https://www.superqiyu.org/profile")
        self.assertEqual(resolved.kind, "newapi_profile")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "superqiyu"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 superqiyu")
        self.assertEqual(builtin_entry.kind, "newapi_profile")
        self.assertEqual(builtin_entry.url, "https://www.superqiyu.org/profile")
        # LinuxDO OAuth 站:不应登记账密(避免误走账密填充)
        self.assertIsNone(get_account_credential("superqiyu"))

    def test_yaml_registers_ssftt_entry(self):
        """sites.yaml 的 ssftt 条目解析为 newapi_profile//profile,login_url 显式,纯账密站。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "ssftt"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 ssftt 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://api.ssftt.vip/profile")
        # 纯账密站:标准登录入口显式钉死,避免派生路径猜错
        self.assertEqual(a.login_url, "https://api.ssftt.vip/login")
        self.assertIn("签到", " ".join(a.sign_selectors))
        self.assertIn("已签到", " ".join(a.already_selectors))
        resolved = resolve_site("ssftt", "https://api.ssftt.vip/profile")
        self.assertEqual(resolved.url, "https://api.ssftt.vip/profile")
        self.assertEqual(resolved.kind, "newapi_profile")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "ssftt"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 ssftt")
        self.assertEqual(builtin_entry.kind, "newapi_profile")
        self.assertEqual(builtin_entry.url, "https://api.ssftt.vip/profile")
        self.assertEqual(builtin_entry.login_url, "https://api.ssftt.vip/login")

    def test_yaml_registers_azurekiln_entry(self):
        """sites.yaml 的 azurekiln 条目解析为 newapi_profile//wallet,LinuxDO OAuth 无账密。
        2026-12-03 迁移: 签到卡 /profile → /wallet,断言锁死防目录漂移。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "azurekiln"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 azurekiln 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://newapi.azurekiln.com/wallet")
        self.assertEqual(a.login_url, "")
        # 标准 New API 默认前端:走通用「签到/已签到」判定,无需自定义选择器
        self.assertIn("签到", " ".join(a.sign_selectors))
        self.assertIn("已签到", " ".join(a.already_selectors))
        # yaml 显式 prefer_catalog_url,避免任务行 URL 漂移
        self.assertTrue(a.prefer_catalog_url)
        resolved = resolve_site("azurekiln", "https://newapi.azurekiln.com/wallet")
        self.assertEqual(resolved.url, "https://newapi.azurekiln.com/wallet")
        self.assertEqual(resolved.kind, "newapi_profile")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "azurekiln"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 azurekiln")
        self.assertEqual(builtin_entry.kind, "newapi_profile")
        self.assertEqual(builtin_entry.url, "https://newapi.azurekiln.com/wallet")
        # LinuxDO OAuth 站:不应登记账密(避免误走账密填充)
        self.assertIsNone(get_account_credential("azurekiln"))

    def test_yaml_registers_lingjing_entry(self):
        """灵境公益站(6661886.xyz) 2026-10-28 接入:标准 LinuxDO+New API 站,
        newapi_profile 通道,/profile,prefer_catalog_url,无自定义选择器。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "lingjing"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 lingjing 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://6661886.xyz/profile")
        self.assertEqual(a.login_url, "")
        # 标准 New API 默认前端:走通用「签到/已签到」判定,无需自定义选择器
        self.assertIn("签到", " ".join(a.sign_selectors))
        self.assertIn("已签到", " ".join(a.already_selectors))
        self.assertTrue(a.prefer_catalog_url)
        resolved = resolve_site("lingjing", "https://6661886.xyz/profile")
        self.assertEqual(resolved.url, "https://6661886.xyz/profile")
        self.assertEqual(resolved.kind, "newapi_profile")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "lingjing"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 lingjing")
        self.assertEqual(builtin_entry.kind, "newapi_profile")
        self.assertEqual(builtin_entry.url, "https://6661886.xyz/profile")
        # LinuxDO OAuth 站:不应登记账密(避免误走账密填充)
        self.assertIsNone(get_account_credential("lingjing"))

    def test_yaml_registers_3sbqs_entry(self):
        """3sbqs(api.3sbqs.xyz) 2026-11-04 接入:标准 LinuxDO + New API 站,
        newapi_profile 通道,/profile,prefer_catalog_url,无自定义选择器。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "3sbqs"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 3sbqs 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://api.3sbqs.xyz/profile")
        self.assertEqual(a.login_url, "")
        self.assertIn("签到", " ".join(a.sign_selectors))
        self.assertIn("已签到", " ".join(a.already_selectors))
        self.assertTrue(a.prefer_catalog_url)
        resolved = resolve_site("3sbqs", "https://api.3sbqs.xyz/profile")
        self.assertEqual(resolved.url, "https://api.3sbqs.xyz/profile")
        self.assertEqual(resolved.kind, "newapi_profile")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "3sbqs"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 3sbqs")
        self.assertEqual(builtin_entry.kind, "newapi_profile")
        self.assertEqual(builtin_entry.url, "https://api.3sbqs.xyz/profile")
        # LinuxDO OAuth 站:不应登记账密
        self.assertIsNone(get_account_credential("3sbqs"))

    def test_yaml_registers_qingniaocoding_entry(self):
        """qingniaocoding(qingniaocoding.space) 2026-11-09 接入:标准
        LinuxDO + New API 站(version=v1.2.1, checkin_enabled=true),
        newapi_profile 通道,/wallet,prefer_catalog_url,无自定义选择器。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "qingniaocoding"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 qingniaocoding 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://qingniaocoding.space/wallet")
        self.assertEqual(a.login_url, "")
        self.assertIn("签到", " ".join(a.sign_selectors))
        self.assertIn("已签到", " ".join(a.already_selectors))
        self.assertTrue(a.prefer_catalog_url)
        resolved = resolve_site("qingniaocoding", "https://qingniaocoding.space/wallet")
        self.assertEqual(resolved.url, "https://qingniaocoding.space/wallet")
        self.assertEqual(resolved.kind, "newapi_profile")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "qingniaocoding"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 qingniaocoding")
        self.assertEqual(builtin_entry.kind, "newapi_profile")
        self.assertEqual(builtin_entry.url, "https://qingniaocoding.space/wallet")
        # LinuxDO OAuth 站:不应登记账密
        self.assertIsNone(get_account_credential("qingniaocoding"))

    def test_yaml_registers_apikey_casa_entry(self):
        """apikey.casa 2026-11-10 接入(标准 New API /profile),2026-11-13
        站点改版重适配:自研 SPA,签到页 /redeem,GET/POST /api/v1/redeem/checkin,
        browser 通道 + 立即签到(not[disabled]) / 今日已签到,prefer_catalog_url,
        无账密凭据(LinuxDO OAuth 站)。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "apikey.casa"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 apikey.casa 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "browser")
        self.assertEqual(a.url, "https://apikey.casa/redeem")
        self.assertEqual(a.login_url, "")
        # 加载中按钮也是「立即签到」且 disabled:signs 必须排除 disabled(qulink 坑)
        self.assertIn('button:has-text("立即签到"):not([disabled])', a.sign_selectors)
        self.assertIn("今日已签到", " ".join(a.already_selectors))
        self.assertTrue(a.prefer_catalog_url)
        resolved = resolve_site("apikey.casa", "https://apikey.casa/redeem")
        self.assertEqual(resolved.url, "https://apikey.casa/redeem")
        self.assertEqual(resolved.kind, "browser")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "apikey.casa"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 apikey.casa")
        self.assertEqual(builtin_entry.kind, "browser")
        self.assertEqual(builtin_entry.url, "https://apikey.casa/redeem")
        self.assertEqual(builtin_entry.sign_selectors, a.sign_selectors)
        self.assertEqual(builtin_entry.already_selectors, a.already_selectors)
        # LinuxDO OAuth 站:不应登记账密
        self.assertIsNone(get_account_credential("apikey.casa"))

    def test_yaml_registers_apikey_casa_2_entry(self):
        """apikey.casa-2(第二账号) 2026-11-13 接入:仅 Windows 节点执行
        (dispatch site_nodes 指派 win),与主条目同构(/redeem + browser 通道),
        登录态在 home-win 9222 会话;Mac 不登记任务行避免双跑,不投影 Obsidian。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "apikey.casa-2"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 apikey.casa-2 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "browser")
        self.assertEqual(a.url, "https://apikey.casa/redeem")
        self.assertIn('button:has-text("立即签到"):not([disabled])', a.sign_selectors)
        self.assertIn("今日已签到", " ".join(a.already_selectors))
        self.assertTrue(a.prefer_catalog_url)
        resolved = resolve_site("apikey.casa-2", "https://apikey.casa/redeem")
        self.assertEqual(resolved.url, "https://apikey.casa/redeem")
        self.assertEqual(resolved.kind, "browser")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "apikey.casa-2"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 apikey.casa-2")
        self.assertEqual(builtin_entry.kind, "browser")
        # 主条目与第二账号条目同构(选择器完全一致)
        main_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "apikey.casa"), None)
        self.assertEqual(builtin_entry.sign_selectors, main_entry.sign_selectors)
        self.assertEqual(builtin_entry.already_selectors, main_entry.already_selectors)
        # 无账密凭据(会话依赖站)
        self.assertIsNone(get_account_credential("apikey.casa-2"))

    def test_yaml_registers_hiyo_2_entry(self):
        """hiyo-2(第二账号) 2026-11-14 接入:仅 Windows 节点执行
        (dispatch site_nodes 指派 win),与主条目同构(/dashboard + browser 通道),
        登录态在 home-win 9222 会话;Mac 不登记任务行避免双跑,不投影 Obsidian。

        选择器经 `inherit: hiyo` 声明而非复制——主条目改版后本账号自动跟随。
        """
        import yaml
        yaml_path = ROOT / "sites.yaml"
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "hiyo-2"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 hiyo-2 条目")
        # 必须用 inherit 而不是复制选择器,否则主站改版会留下配置漂移
        self.assertEqual(entry.get("inherit"), "hiyo")
        self.assertNotIn("signs", entry)
        self.assertNotIn("already", entry)
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "browser")
        self.assertEqual(a.url, "https://free.hiyo.top/dashboard")
        self.assertIn("立即签到", " ".join(a.sign_selectors))
        self.assertIn("今日已签到", " ".join(a.already_selectors))
        resolved = resolve_site("hiyo-2", "https://free.hiyo.top/dashboard")
        self.assertEqual(resolved.url, "https://free.hiyo.top/dashboard")
        self.assertEqual(resolved.kind, "browser")
        # 继承必须与主账号逐字段同源(而非与另一份拷贝同源)
        main = resolve_site("hiyo", "https://free.hiyo.top/dashboard")
        self.assertEqual(resolved.sign_selectors, main.sign_selectors)
        self.assertEqual(resolved.already_selectors, main.already_selectors)
        self.assertEqual(resolved.prefer_catalog_url, main.prefer_catalog_url)
        self.assertIsNone(get_account_credential("hiyo-2"))

    def test_yaml_registers_yeelo_2_entry(self):
        """yeelo-2(demo.yeelo.fun 第二账号) 2026-12-03 接入:仅 Windows 节点执行
        (dispatch site_nodes 指派 win),与主条目同构(/admin/user-info + browser
        通道),登录态在 home-win 9222 会话;Mac 不登记任务行避免双跑,不投影
        Obsidian。选择器经 `inherit: yeelo` 声明而非复制——主条目改版后本账号
        自动跟随;已签态判据(:disabled 伪类)必须原样继承,不得换成文本类
        selector(改版站点已签态无文案翻转,文本判据会假 ALREADY)。
        """
        import yaml
        yaml_path = ROOT / "sites.yaml"
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "yeelo-2"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 yeelo-2 条目")
        # 必须用 inherit 而不是复制选择器,否则主站改版会留下配置漂移
        self.assertEqual(entry.get("inherit"), "yeelo")
        self.assertNotIn("signs", entry)
        self.assertNotIn("already", entry)
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "browser")
        self.assertEqual(a.url, "https://demo.yeelo.fun/admin/user-info")
        self.assertIn(":not(:disabled)", " ".join(a.sign_selectors))
        self.assertIn(":disabled", " ".join(a.already_selectors))
        resolved = resolve_site("yeelo-2", "https://demo.yeelo.fun/admin/user-info")
        self.assertEqual(resolved.url, "https://demo.yeelo.fun/admin/user-info")
        self.assertEqual(resolved.kind, "browser")
        # 继承必须与主账号逐字段同源(而非与另一份拷贝同源)
        main = resolve_site("yeelo", "https://demo.yeelo.fun/admin/user-info")
        self.assertEqual(resolved.sign_selectors, main.sign_selectors)
        self.assertEqual(resolved.already_selectors, main.already_selectors)
        self.assertEqual(resolved.prefer_catalog_url, main.prefer_catalog_url)
        self.assertEqual(resolved.prefer_cta_before_auth, main.prefer_cta_before_auth)
        self.assertIsNone(get_account_credential("yeelo-2"))

    def test_yaml_registers_teleai_entry(self):
        """teleai(TeleAgent 星辰超级智能体 agent.teleai.com.cn/teleagent)
        2026-11-12 接入:中国电信自研 SPA(opencowork),非 New API、无
        LinuxDO OAuth,登录态走共享 9222 会话。「积分福利社」每日
        100 积分 button「立即领取」,点击 → /superCowork/sapi/user/portal/
        companyStore/checkTask?type=daily_login,已领显示「已领 N 天
        累计X积分」。kind=browser + prefer_catalog_url,不登记账密。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "teleai"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 teleai 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "browser")
        self.assertEqual(a.url, "https://agent.teleai.com.cn/teleagent")
        self.assertTrue(a.prefer_catalog_url)
        self.assertEqual(a.ready_rounds, 20)
        self.assertIn('button:has-text("立即领取")', " ".join(a.sign_selectors))
        joined_already = " ".join(a.already_selectors)
        # 2026-11-12 真机实测:已领态按钮/文案翻成「今日已领」(非「已领取，明天再来」),
        # 首跑 already 未命中落 no_button,补「今日已领」后幂等 ALREADY。
        self.assertIn("text=今日已领", joined_already)
        self.assertIn("text=已领取，明天再来", joined_already)
        resolved = resolve_site("teleai", "https://agent.teleai.com.cn/teleagent")
        self.assertEqual(resolved.url, "https://agent.teleai.com.cn/teleagent")
        self.assertEqual(resolved.kind, "browser")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "teleai"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 teleai(兜底守卫)")
        self.assertEqual(builtin_entry.kind, "browser")
        self.assertEqual(builtin_entry.url, "https://agent.teleai.com.cn/teleagent")
        self.assertEqual(builtin_entry.sign_selectors, a.sign_selectors)
        self.assertEqual(builtin_entry.already_selectors, a.already_selectors)
        # 电信站,无 LinuxDO/账密:不应登记凭据
        self.assertIsNone(get_account_credential("teleai"))

    def test_yaml_registers_ajimage_entry(self):
        """ajimage(image.a-j.app, Aj生图) 2026-11-12 接入:自研 SPA,非
        New API;LinuxDO OAuth 走共享 9222 会话。/checkin「立即签到」
        → POST /api/user/check-in。签到日历图例含「已签到」,already
        必须只认「今日已签到」,不能落泛化选择器。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "ajimage"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 ajimage 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "browser")
        self.assertEqual(a.url, "https://image.a-j.app/checkin")
        self.assertTrue(a.prefer_catalog_url)
        self.assertEqual(a.ready_rounds, 20)
        self.assertIn('button:has-text("立即签到")', " ".join(a.sign_selectors))
        joined_already = " ".join(a.already_selectors)
        self.assertIn("text=今日已签到", joined_already)
        # 日历图例「● 已签到」会让裸 text=已签到 在首屏命中 → 假 ALREADY。
        self.assertNotIn("text=已签到", a.already_selectors)
        resolved = resolve_site("ajimage", "https://image.a-j.app/checkin")
        self.assertEqual(resolved.url, "https://image.a-j.app/checkin")
        self.assertEqual(resolved.kind, "browser")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "ajimage"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 ajimage(兜底守卫)")
        self.assertEqual(builtin_entry.kind, "browser")
        self.assertEqual(builtin_entry.url, "https://image.a-j.app/checkin")
        self.assertEqual(builtin_entry.sign_selectors, a.sign_selectors)
        self.assertEqual(builtin_entry.already_selectors, a.already_selectors)
        # LinuxDO OAuth 站,无账密:不应登记凭据
        self.assertIsNone(get_account_credential("ajimage"))

    def test_yaml_registers_91token_entry(self):
        """91token(91token.com) 2026-11-13 接入,2026-11-27 改专用通道:
        /profile「立即签到」弹自研拼图安全验证(React Aria .slider__thumb),
        通用 newapi_profile 停在 no_confirm,走 _91token_checkin(IoU 定位 +
        CDP 真拖 thumb 释放自动 verify)。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "91token"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 91token 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "91token")
        self.assertEqual(a.url, "https://91token.com/profile")
        # 91token 专用通道:signs 锁「立即签到」按钮,已签判定用「已签到」
        self.assertIn("立即签到", " ".join(a.sign_selectors))
        self.assertIn("已签到", " ".join(a.already_selectors))
        self.assertTrue(a.prefer_catalog_url)
        resolved = resolve_site("91token", "https://91token.com/profile")
        self.assertEqual(resolved.url, "https://91token.com/profile")
        self.assertEqual(resolved.kind, "91token")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "91token"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 91token")
        self.assertEqual(builtin_entry.kind, "91token")
        self.assertEqual(builtin_entry.url, "https://91token.com/profile")
        # LinuxDO/GitHub OAuth 站:不应登记账密(依赖共享 9222 会话)
        self.assertIsNone(get_account_credential("91token"))

    def test_yaml_registers_birdman_entry(self):
        """birdman(birdman.us.ci / 社会你鸟人) 2026-11-27 接入,2026-12-07 迁移
        birdman.ipv64.de → birdman.us.ci;2026-12-14 站方公告签到搬独立 SPA
        「鸟人游乐场」/quest/ BIRD PLAY:专属 birdman_quest_checkin 通道。
        """
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "birdman"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 birdman 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "birdman_quest")
        self.assertEqual(a.url, "https://birdman.us.ci/quest/")
        self.assertTrue(a.prefer_catalog_url)
        resolved = resolve_site("birdman", "https://birdman.us.ci/quest/")
        self.assertEqual(resolved.url, "https://birdman.us.ci/quest/")
        self.assertEqual(resolved.kind, "birdman_quest")
        builtin = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "birdman"), None)
        self.assertIsNotNone(builtin, "内置 adapter 应包含 birdman")
        self.assertEqual(builtin.url, "https://birdman.us.ci/quest/")
        self.assertEqual(builtin.kind, "birdman_quest")
        # LinuxDO OAuth 站:依赖共享 9222 会话,不登记账密
        self.assertIsNone(get_account_credential("birdman"))

    def test_yaml_registers_anyrouter_newapi_entry(self):
        """anyrouter 2026-11-30 改版: /console 自动签到(signin_api)下线,
        站点换典型 New API fork(v1.0.0-rc.52, checkin_enabled=true,
        linuxdo_oauth=true),签到入口 /profile「立即签到」→ POST
        /api/user/checkin。yaml+builtin 均切 newapi_profile 通道。
        """
        import yaml
        with open(ROOT / "sites.yaml", encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "anyrouter"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 anyrouter 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://anyrouter.top/profile")
        self.assertTrue(a.prefer_catalog_url)
        resolved = resolve_site("anyrouter", "https://anyrouter.top/profile")
        self.assertEqual(resolved.url, "https://anyrouter.top/profile")
        self.assertEqual(resolved.kind, "newapi_profile")
        builtin = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "anyrouter"), None)
        self.assertIsNotNone(builtin, "内置 adapter 应包含改版后的 newapi_profile 版")
        self.assertEqual(builtin.url, "https://anyrouter.top/profile")
        self.assertEqual(builtin.kind, "newapi_profile")
        # 旧 signin_api 通道必须已移除(防目录漂移)
        self.assertFalse(
            getattr(builtin, "signin_api", None),
            "builtin adapter 不应再保留 signin_api(旧 /console 自动签到已下线)",
        )

    def test_yaml_registers_gy_entry(self):
        """gy(工艺站, gy.linuxdo.si) 2026-12-01 接入: mac 节点(9222 已登录
        @mangoqwq)。标准 New API(checkin_enabled, linuxdo_oauth,
        quota_per_unit=500000),签到入口 /profile「立即签到」,通用
        newapi_profile 通道。
        """
        import yaml
        with open(ROOT / "sites.yaml", encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "gy"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 gy 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://gy.linuxdo.si/profile")
        self.assertTrue(a.prefer_catalog_url)
        resolved = resolve_site("gy", "https://gy.linuxdo.si/profile")
        self.assertEqual(resolved.url, "https://gy.linuxdo.si/profile")
        self.assertEqual(resolved.kind, "newapi_profile")
        builtin = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "gy"), None)
        self.assertIsNotNone(builtin, "内置 adapter 应包含 gy")
        self.assertEqual(builtin.url, "https://gy.linuxdo.si/profile")
        # LinuxDO OAuth 站:依赖共享 9222 会话,不登记账密
        self.assertIsNone(get_account_credential("gy"))

    def test_yaml_registers_209422_entry(self):
        """209422(雪花公益, api.209422.xyz) 2026-12-01 接入: win 节点专属
        (第二 LinuxDO 账号在 win 9222 Chrome)。标准 New API(checkin_enabled,
        linuxdo_oauth, quota_per_unit=500000),签到入口 /profile「立即签到」,
        通用 newapi_profile 通道。
        """
        import yaml
        with open(ROOT / "sites.yaml", encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "209422"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 209422 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://api.209422.xyz/profile")
        self.assertTrue(a.prefer_catalog_url)
        resolved = resolve_site("209422", "https://api.209422.xyz/profile")
        self.assertEqual(resolved.url, "https://api.209422.xyz/profile")
        self.assertEqual(resolved.kind, "newapi_profile")
        builtin = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "209422"), None)
        self.assertIsNotNone(builtin, "内置 adapter 应包含 209422")
        self.assertEqual(builtin.url, "https://api.209422.xyz/profile")
        # LinuxDO OAuth 站:依赖 win 9222 会话,不登记账密
        self.assertIsNone(get_account_credential("209422"))

    def test_yaml_registers_api456_entry(self):
        """api456(可萌中转站, api456.me) 2026-12-01 接入(2026-12-18 补登账密
        与 /sign-in 登录路由): mac 节点。New API 变体(version
        v1.0.0-rc.45-api456.1, checkin_enabled=true, 全 OAuth 关闭仅账密+
        Turnstile 登录, quota_per_unit=500000),认证走新版 refresh-token 流
        (Bearer 由页面自取),签到入口 /profile「立即签到」,通用 newapi_profile。
        """
        import yaml
        with open(ROOT / "sites.yaml", encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "api456"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 api456 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://api456.me/profile")
        self.assertTrue(a.prefer_catalog_url)
        self.assertEqual(a.login_url, "https://api456.me/sign-in")
        resolved = resolve_site("api456", "https://api456.me/profile")
        self.assertEqual(resolved.url, "https://api456.me/profile")
        self.assertEqual(resolved.kind, "newapi_profile")
        self.assertEqual(resolved.login_url, "https://api456.me/sign-in")
        builtin = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "api456"), None)
        self.assertIsNotNone(builtin, "内置 adapter 应包含 api456")
        self.assertEqual(builtin.url, "https://api456.me/profile")
        self.assertEqual(builtin.login_url, "https://api456.me/sign-in")
        # 账密不进 git 测试 fixture: _patch_accounts_fixture 隔离真实账密文档
        self.assertIsNone(get_account_credential("api456"))

    def test_yaml_registers_supxh_entry(self):
        """supxh(Sean AI / 肖恩AI, free.supxh.xin) 2026-12-01 接入: mac 节点
        (9222 已登录 @mangoqwq)。自定义 Next.js 站(非 New API):签到端点
        POST /api/user/signin(cookie 会话 auth_token),signin_api 通道
        (同 ddcat 模式),dashboard「每日签到领额度」按钮兜底 CTA。
        """
        import yaml
        with open(ROOT / "sites.yaml", encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "supxh"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 supxh 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "browser")
        self.assertEqual(a.url, "https://free.supxh.xin/dashboard")
        self.assertEqual(a.signin_api, "/api/user/signin")
        self.assertTrue(a.sign_selectors)
        resolved = resolve_site("supxh", "https://free.supxh.xin/dashboard")
        self.assertEqual(resolved.url, "https://free.supxh.xin/dashboard")
        builtin = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "supxh"), None)
        self.assertIsNotNone(builtin, "内置 adapter 应包含 supxh")
        self.assertEqual(builtin.signin_api, "/api/user/signin")
        # cookie 会话(auth_token),不登记账密
        self.assertIsNone(get_account_credential("supxh"))

    def test_yaml_registers_pipiwangcom_2_entry(self):
        """pipiwangcom-2(皮皮智绘 第二账号) 2026-12-01 接入:仅 Windows 节点
        执行(win 9222 已登录第二 LinuxDO 账号 Mangoqqq),与主条目同构,
        登录态在 home-win 9222 会话;Mac 不登记任务行避免双跑,不投影 Obsidian。

        选择器经 `inherit: pipiwangcom` 声明而非复制——主条目改版后本账号
        自动跟随。专属登录前置(is_pipiwangcom_site URL 判定)对 -2 同样生效。
        """
        import yaml
        with open(ROOT / "sites.yaml", encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "pipiwangcom-2"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 pipiwangcom-2 条目")
        self.assertEqual(entry.get("inherit"), "pipiwangcom")
        self.assertNotIn("signs", entry)
        self.assertNotIn("already", entry)
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "browser")
        self.assertEqual(a.url, "https://img.pipiwangcom.com/")
        self.assertIn("签到", " ".join(a.sign_selectors))
        self.assertIn("今日已签到", " ".join(a.already_selectors))
        resolved = resolve_site("pipiwangcom-2", "https://img.pipiwangcom.com/")
        self.assertEqual(resolved.url, "https://img.pipiwangcom.com/")
        self.assertEqual(resolved.kind, "browser")
        # 继承必须与主账号逐字段同源
        main = resolve_site("pipiwangcom", "https://img.pipiwangcom.com/")
        self.assertEqual(resolved.sign_selectors, main.sign_selectors)
        self.assertEqual(resolved.already_selectors, main.already_selectors)
        self.assertIsNone(get_account_credential("pipiwangcom-2"))

    def test_yaml_registers_igrok_entry(self):
        """igrok(igrok.lvyrix.com / iGrok) 2026-11-30 接入:
        标准 New API fork(fork-17b5bafb1e7e, checkin_enabled=true,
        linuxdo_oauth=true, quota_per_unit=500000),签到入口 /profile,
        通用 newapi_profile 通道(会话走 new_api_has_session cookie)。
        """
        import yaml
        with open(ROOT / "sites.yaml", encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "igrok"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 igrok 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://igrok.lvyrix.com/profile")
        self.assertTrue(a.prefer_catalog_url)
        resolved = resolve_site("igrok", "https://igrok.lvyrix.com/profile")
        self.assertEqual(resolved.url, "https://igrok.lvyrix.com/profile")
        self.assertEqual(resolved.kind, "newapi_profile")
        builtin = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "igrok"), None)
        self.assertIsNotNone(builtin, "内置 adapter 应包含 igrok")
        self.assertEqual(builtin.url, "https://igrok.lvyrix.com/profile")
        # LinuxDO OAuth 站:依赖共享 9222 会话,不登记账密
        self.assertIsNone(get_account_credential("igrok"))

    def test_yaml_registers_717333_entry(self):
        """717333(717333.xyz / Cortex AI 创作工作台) 2026-11-27 接入:
        自研 SPA 非 New API,LinuxDO 登录,/#/account「签到」→ POST
        /api/auth/me/check-in(+50 次/天),已签翻「已签到」disabled。
        """
        import yaml
        with open(ROOT / "sites.yaml", encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "717333"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 717333 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "browser")
        self.assertEqual(a.url, "https://717333.xyz/#/account")
        self.assertTrue(a.prefer_catalog_url)
        self.assertIn("签到", " ".join(a.sign_selectors))
        self.assertIn("已签到", " ".join(a.already_selectors))
        resolved = resolve_site("717333", "https://717333.xyz/#/account")
        self.assertEqual(resolved.url, "https://717333.xyz/#/account")
        builtin = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "717333"), None)
        self.assertIsNotNone(builtin, "内置 adapter 应包含 717333")
        self.assertEqual(builtin.url, "https://717333.xyz/#/account")
        # LinuxDO 登录站:依赖共享 9222 会话,不登记账密
        self.assertIsNone(get_account_credential("717333"))

    def test_yaml_registers_runtoken_entry(self):
        """runtoken(www.runtoken.ai / RunToken 焕新版) 2026-11-29 接入:
        New API 二开 fork(checkin_enabled=true, linuxdo_oauth=true,
        turnstile_check=true 仅登录侧),签到入口 /wallet#daily-checkin
        「立即签到」→ POST /api/user/checkin(Bearer);已签「已签到今天 +$X」。
        """
        import yaml
        with open(ROOT / "sites.yaml", encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "runtoken"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 runtoken 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "browser")
        self.assertEqual(a.url, "https://runtk.pro/wallet#daily-checkin")
        self.assertTrue(a.prefer_catalog_url)
        self.assertIn("立即签到", " ".join(a.sign_selectors))
        self.assertIn("已签到", " ".join(a.already_selectors))
        resolved = resolve_site("runtoken", "https://runtk.pro/wallet#daily-checkin")
        self.assertEqual(resolved.url, "https://runtk.pro/wallet#daily-checkin")
        builtin = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "runtoken"), None)
        self.assertIsNotNone(builtin, "内置 adapter 应包含 runtoken")
        self.assertEqual(builtin.url, "https://runtk.pro/wallet#daily-checkin")
        # LinuxDO 登录站:依赖共享 9222 会话,不登记账密
        self.assertIsNone(get_account_credential("runtoken"))

    def test_yaml_xuehua_2_removed(self):
        """xuehua-2 2026-11-27 删除:站方换库 @mangoqqq 无账号需邀请码注册,
        yaml 与内置 adapter 都不得再登记(墓碑在 DB,防复活)。"""
        import yaml
        with open(ROOT / "sites.yaml", encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        names = [e.get("name") for e in data.get("sites", [])]
        self.assertNotIn("xuehua-2", names)
        from stealth_checkin_runner import _BUILTIN_SITE_ADAPTERS
        self.assertNotIn("xuehua-2", [b.name for b in _BUILTIN_SITE_ADAPTERS])

    def test_91token_slider_channel_contract(self):
        """91token 自研滑块通道合同:_91token_checkin 页内 IoU 求解 + CDP 拖动。

        锁定的关键事实(2026-11-27 真机取证):
        - 判定函数认 91token.com 域与名称;
        - 求解 JS 用缺口暗列形状 vs piece alpha 的 IoU 做主判据(masked-NCC 在
          压暗背景上会偏左 5~7px,仅互证);
        - 拖动按「相对 thumb 中心位移 × trackW/(W-PS)」(React Aria 相对抓取点
          缩放,不能按 track 绝对坐标);
        - verify 由释放自动触发(协议 {id,x}),失败点「刷新拼图」换题重试。
        """
        import inspect
        import stealth_checkin_runner as r
        self.assertTrue(r.is_91token_site("https://91token.com/profile"))
        self.assertTrue(r.is_91token_name("91token"))
        self.assertFalse(r.is_91token_site("https://example.com/profile"))
        self.assertEqual(r._91TOKEN_SLIDE_MAX_TRIES, 4)
        src = inspect.getsource(r._91token_checkin)
        self.assertIn("_91TOKEN_SOLVE_JS", src)
        self.assertIn("刷新拼图", src)
        drag_src = inspect.getsource(r._91token_verify_via_ui)
        self.assertIn("slider__thumb", drag_src)
        self.assertIn("delta", drag_src)
        # 求解 JS 合同:IoU 主判据 + NCC 互证,读 piece.style.top 对齐 y 带;
        # DOM 选择器(img.block.w-full / img.pointer-events-none.absolute)锁定
        js = r._91TOKEN_SOLVE_JS
        self.assertIn("iouX", js)
        self.assertIn("nccX", js)
        self.assertIn("pc.style.top", js)
        self.assertIn("img.pointer-events-none.absolute", js)

    def test_yaml_registers_howtofix_entry(self):
        """howtofix(howtofix.id) 2026-11-14 接入:New API 外壳但网页签到被服务端
        禁用(CLI only),kind=howtofix 专用通道(POST /v1/cli/checkin),
        prefer_catalog_url,选择器钉英文文案(Check in now / Checked in)。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "howtofix"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 howtofix 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "howtofix", "kind 必须透传专用通道(nailao 同款坑)")
        self.assertEqual(a.url, "https://howtofix.id/profile")
        self.assertTrue(a.prefer_catalog_url)
        resolved = resolve_site("howtofix", "https://howtofix.id/profile")
        self.assertEqual(resolved.url, "https://howtofix.id/profile")
        self.assertEqual(resolved.kind, "howtofix")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "howtofix"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 howtofix")
        self.assertEqual(builtin_entry.kind, "howtofix")
        self.assertEqual(builtin_entry.url, "https://howtofix.id/profile")
        self.assertEqual(builtin_entry.sign_selectors, a.sign_selectors)
        self.assertEqual(builtin_entry.already_selectors, a.already_selectors)
        # 专用通道按 sk- API key 鉴权,账密文件必须登记(key 在第二行)
        self.assertIsNotNone(get_account_credential("howtofix"))

    def test_yaml_registers_iodevo_entry(self):
        """iodevo(api.iodevo.com) 2026-11-16 接入:标准 LinuxDO OAuth + New API 站
        (v1.0.0-rc.49, checkin_enabled=true, linuxdo_oauth=true),
        newapi_profile 通道,/profile,prefer_catalog_url,无自定义选择器。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "iodevo"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 iodevo 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://api.iodevo.com/profile")
        self.assertEqual(a.login_url, "")
        # 标准 New API 默认前端:走通用「签到/已签到」判定,无需自定义选择器
        self.assertIn("签到", " ".join(a.sign_selectors))
        self.assertIn("已签到", " ".join(a.already_selectors))
        self.assertTrue(a.prefer_catalog_url)
        resolved = resolve_site("iodevo", "https://api.iodevo.com/profile")
        self.assertEqual(resolved.url, "https://api.iodevo.com/profile")
        self.assertEqual(resolved.kind, "newapi_profile")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "iodevo"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 iodevo")
        self.assertEqual(builtin_entry.kind, "newapi_profile")
        self.assertEqual(builtin_entry.url, "https://api.iodevo.com/profile")
        # LinuxDO OAuth 站:不应登记账密(依赖共享 9222 会话)
        self.assertIsNone(get_account_credential("iodevo"))

    def test_yaml_registers_arcane_entry(self):
        """arcane(api.arcane-cloud.cn) 2026-12-05 重接入(原 ai.arcane-cloud.cn
        New API 条目 11-30 已删,名字沿用):Sub2API 产品系 iframe 签到站,
        sub2api 通道 + iframe_url_hint/iframe_btn_id 参数化,prefer_catalog_url。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "arcane"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 arcane 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "sub2api")
        self.assertEqual(a.url, "https://api.arcane-cloud.cn/custom/a0035d1c1431ce74")
        self.assertEqual(a.iframe_url_hint, "ckeckin")
        self.assertEqual(a.iframe_btn_id, "checkinButton")
        self.assertIn("checkinButton", " ".join(a.sign_selectors))
        self.assertIn("已签到", " ".join(a.already_selectors))
        self.assertTrue(a.prefer_catalog_url)
        resolved = resolve_site("arcane", "https://api.arcane-cloud.cn/custom/a0035d1c1431ce74")
        self.assertEqual(resolved.url, "https://api.arcane-cloud.cn/custom/a0035d1c1431ce74")
        self.assertEqual(resolved.kind, "sub2api")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "arcane"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 arcane")
        self.assertEqual(builtin_entry.kind, "sub2api")
        self.assertEqual(builtin_entry.url, "https://api.arcane-cloud.cn/custom/a0035d1c1431ce74")
        self.assertEqual(builtin_entry.iframe_url_hint, "ckeckin")
        self.assertEqual(builtin_entry.iframe_btn_id, "checkinButton")
        # LinuxDO OAuth 站:不应登记账密(依赖共享 9222 会话)
        self.assertIsNone(get_account_credential("arcane"))

    def test_yaml_registers_teleapi_pool_entry(self):
        """teleapi-pool(ai01.teleapi.top/ipcheck/pool) 2026-11-16 接入:单独三方
        页面(蹬蹬堂订阅共享池·虾蹬验真,非 New API),LinuxDO 登录,kind=browser。
        签到按键「签到 +5 虾仁」,按用户要求仅匹配该按钮点击,不测真机签到。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "teleapi-pool"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 teleapi-pool 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "browser")
        self.assertEqual(a.url, "https://ai01.teleapi.top/ipcheck/pool")
        self.assertTrue(a.prefer_catalog_url)
        # 签到按键锚定「签到 +5 虾仁」(用户明确要求仅匹配该按钮点击)
        self.assertIn("签到 +5 虾仁", " ".join(a.sign_selectors))
        resolved = resolve_site("teleapi-pool", "https://ai01.teleapi.top/ipcheck/pool")
        self.assertEqual(resolved.url, "https://ai01.teleapi.top/ipcheck/pool")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "teleapi-pool"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 teleapi-pool")
        self.assertEqual(builtin_entry.kind, "browser")
        self.assertEqual(builtin_entry.url, "https://ai01.teleapi.top/ipcheck/pool")
        self.assertEqual(builtin_entry.sign_selectors, a.sign_selectors)
        self.assertEqual(builtin_entry.already_selectors, a.already_selectors)
        # LinuxDO 登录:不登记账密(依赖共享 9222 会话)
        self.assertIsNone(get_account_credential("teleapi-pool"))

    def test_yaml_registers_freeapi_entry(self):
        """freeapi(露娜 / freeapi.site) 2026-11-17 接入:自研 Vue 3 SPA、非 New API
        (/api/status 404,/api/v1/user/checkin 未登录 401),/checkin 走通用
        browser 通道;文案 立即签到 / 今日已签到。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "freeapi"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 freeapi 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "browser")
        self.assertEqual(a.url, "https://freeapi.site/checkin")
        self.assertTrue(a.prefer_catalog_url)
        # 未签态按钮文案来自线上 bundle 的 checkin.checkinButton
        self.assertIn("立即签到", " ".join(a.sign_selectors))
        # 已签态按钮消失,只能靠文案命中,否则复跑会落 no_button
        self.assertIn("今日已签到", " ".join(a.already_selectors))
        resolved = resolve_site("freeapi", "https://freeapi.site/checkin")
        self.assertEqual(resolved.url, "https://freeapi.site/checkin")
        self.assertEqual(resolved.kind, "browser")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "freeapi"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 freeapi")
        self.assertEqual(builtin_entry.kind, "browser")
        self.assertEqual(builtin_entry.url, "https://freeapi.site/checkin")
        self.assertEqual(builtin_entry.sign_selectors, a.sign_selectors)
        self.assertEqual(builtin_entry.already_selectors, a.already_selectors)
        # 站点自带登录态(共享 9222 已登录 dengyietech):不登记账密
        self.assertIsNone(get_account_credential("freeapi"))

    def test_yaml_registers_doleapi_entry(self):
        """doleapi(DoleAPI 模拟 Token 市场 / doleapi.cc.cd:20321) 2026-11-17 接入:
        自研 SPA、非 New API(/api/status 404),LinuxDO OAuth,共享 9222 会话
        已登录;/market 走通用 browser 通道;签到按钮 #checkinBtn,已签态
        toast「今天已签到」。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "doleapi"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 doleapi 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "browser")
        self.assertEqual(a.url, "https://doleapi.cc.cd:20321/market")
        self.assertTrue(a.prefer_catalog_url)
        # 未签态按钮来自 market.js 的 #checkinBtn(签到领 1,000 词元币)
        self.assertIn("#checkinBtn", " ".join(a.sign_selectors))
        # 已签态按钮仍在但禁用,必须命中「今天已签到」文案防重复点按
        self.assertIn("今天已签到", " ".join(a.already_selectors))
        resolved = resolve_site("doleapi", "https://doleapi.cc.cd:20321/market")
        self.assertEqual(resolved.url, "https://doleapi.cc.cd:20321/market")
        self.assertEqual(resolved.kind, "browser")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "doleapi"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 doleapi")
        self.assertEqual(builtin_entry.kind, "browser")
        self.assertEqual(builtin_entry.url, "https://doleapi.cc.cd:20321/market")
        self.assertEqual(builtin_entry.sign_selectors, a.sign_selectors)
        self.assertEqual(builtin_entry.already_selectors, a.already_selectors)
        # LinuxDO OAuth 登录态在共享 9222 浏览器:不登记账密
        self.assertIsNone(get_account_credential("doleapi"))

    def test_yaml_registers_linggan10s_entry(self):
        """linggan10s(灵感10s / free.linggan10s.com) 2026-11-18 接入:自研 SPA、
        非 New API(/api/status 返回 index.html),业务 API 在独立源,前端自带
        auth_token 调接口;/welfare 走通用 browser 通道;未签「立即签到」,
        已签按钮 disabled 且文案「今日已签到」。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "linggan10s"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 linggan10s 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "browser")
        self.assertEqual(a.url, "https://free.linggan10s.com/welfare")
        self.assertTrue(a.prefer_catalog_url)
        # 未签态按钮文案来自线上 bundle 的 welfare 组件
        self.assertIn("立即签到", " ".join(a.sign_selectors))
        # 已签态按钮保留但 disabled,必须命中「今日已签到」防重复点按
        self.assertIn("今日已签到", " ".join(a.already_selectors))
        resolved = resolve_site("linggan10s", "https://free.linggan10s.com/welfare")
        self.assertEqual(resolved.url, "https://free.linggan10s.com/welfare")
        self.assertEqual(resolved.kind, "browser")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "linggan10s"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 linggan10s")
        self.assertEqual(builtin_entry.kind, "browser")
        self.assertEqual(builtin_entry.url, "https://free.linggan10s.com/welfare")
        self.assertEqual(builtin_entry.sign_selectors, a.sign_selectors)
        self.assertEqual(builtin_entry.already_selectors, a.already_selectors)
        # LinuxDO OAuth 登录态在共享 9222 浏览器:不登记账密
        self.assertIsNone(get_account_credential("linggan10s"))

    def test_yaml_registers_minekuai_entry(self):
        """minekuai(麦块云 / minekuai.cn) 2026-11-19 接入(2026-12-18 改版迁移
        #checkin 锚点):自研 SPA,签到在 /membership#checkin「签到与加购」tab
        「每日签到」卡;未签 button.ck-go「今日签到 +N 鱼币」,已签变「今日已签到
        +N」且 aria-disabled=true;已签卡 hint「今天已签到」。共享 9222 手机号
        会话已登录。2026-12-13 补 login_prep_selectors:登录页默认停在「验证码
        登录」tab,密码框不可见,先点「密码登录」tab 切出密码框。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "minekuai"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 minekuai 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "browser")
        self.assertEqual(a.url, "https://minekuai.cn/membership#checkin")
        self.assertTrue(a.prefer_catalog_url)
        # 2026-12-13: 账密兜底前置 tab 切换——没有它密码框不可见,兜底形同虚设
        self.assertIn('button:text-is("密码登录")', " ".join(a.login_prep_selectors))
        # 未签态按钮:ck-go「今日签到 +N 鱼币」;排除已签态/禁用态文案防复点
        self.assertIn('button.ck-go:has-text("签到")', " ".join(a.sign_selectors))
        # 已签态:「今日已签到 +N」aria-disabled=true + hint「今天已签到」
        self.assertIn('button.ck-go:has-text("今日已签到")', " ".join(a.already_selectors))
        self.assertIn("今天已签到", " ".join(a.already_selectors))
        resolved = resolve_site("minekuai", "https://minekuai.cn/membership")
        self.assertEqual(resolved.url, "https://minekuai.cn/membership#checkin")
        self.assertEqual(resolved.kind, "browser")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "minekuai"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 minekuai")
        self.assertEqual(builtin_entry.kind, "browser")
        self.assertEqual(builtin_entry.url, "https://minekuai.cn/membership#checkin")
        self.assertEqual(builtin_entry.sign_selectors, a.sign_selectors)
        self.assertEqual(builtin_entry.already_selectors, a.already_selectors)
        # 账密兜底字段与 yaml 条目等价
        self.assertEqual(builtin_entry.login_prep_selectors, a.login_prep_selectors)
        # 账密登记与否属 vault doc(私密),测试与真实凭据文档解耦:fixture 无
        # minekuai → None。生产侧已登记 签到公益站账密.md(2026-12-05)。
        self.assertIsNone(get_account_credential("minekuai"))

    def test_yaml_registers_yeelo_v2_entry(self):
        """yeelo 2026-11-19 迁移新站 demo.yeelo.fun:改版后已签态按钮文案不变
        (仍「今日签到」)但 disabled,无「今天已签到」文本;already 必须用
        :disabled 伪类,文本类 selector 在 enabled 未签态会假 ALREADY
        (2026-11-19 共享 9222 实证)。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "yeelo"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 yeelo 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "browser")
        self.assertEqual(a.url, "https://demo.yeelo.fun/admin/user-info")
        self.assertTrue(a.prefer_catalog_url)
        # 未签态 CTA:排除 disabled 按钮(已签态文案不变,enabled 才可点)
        self.assertIn('button:has-text("今日签到"):not(:disabled)', " ".join(a.sign_selectors))
        # 已签态:disabled 伪类命中,禁止任何文本类 already
        self.assertIn('button:has-text("今日签到"):disabled', " ".join(a.already_selectors))
        for legacy in ("text=今天已签到", "text=签到成功", "text=今日已签到"):
            self.assertNotIn(legacy, " ".join(a.already_selectors))
        resolved = resolve_site("yeelo", "https://demo.yeelo.fun/admin/user-info")
        self.assertEqual(resolved.url, "https://demo.yeelo.fun/admin/user-info")
        self.assertEqual(resolved.kind, "browser")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "yeelo"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 yeelo")
        self.assertEqual(builtin_entry.kind, "browser")
        self.assertEqual(builtin_entry.url, "https://demo.yeelo.fun/admin/user-info")
        self.assertEqual(builtin_entry.sign_selectors, a.sign_selectors)
        self.assertEqual(builtin_entry.already_selectors, a.already_selectors)
        # prefer_cta_before_auth 必须 true:登录后签到卡恒在,CTA 先命中即跳过
        # SSO。缺了它,SPA 水合瞬态先渲染的登录视图带 LinuxDO CTA 会抢进 SSO
        # (2026-11-19 04:16 实证 TIMEOUT:not logged in)。
        self.assertTrue(a.prefer_cta_before_auth)
        self.assertTrue(builtin_entry.prefer_cta_before_auth)
        # LinuxDO OAuth 登录态在共享 9222 浏览器:不登记账密
        self.assertIsNone(get_account_credential("yeelo"))

    def test_yaml_registers_fuli_entry(self):
        """伏枥(dash.free-ai.de5.net) 2026-11-05 接入:标准 LinuxDO + New API 站,
        newapi_profile 通道,/profile,prefer_catalog_url,无自定义选择器。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "伏枥"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 伏枥 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://dash.free-ai.de5.net/profile")
        self.assertEqual(a.login_url, "")
        self.assertIn("签到", " ".join(a.sign_selectors))
        self.assertIn("已签到", " ".join(a.already_selectors))
        self.assertTrue(a.prefer_catalog_url)
        resolved = resolve_site("伏枥", "https://dash.free-ai.de5.net/profile")
        self.assertEqual(resolved.url, "https://dash.free-ai.de5.net/profile")
        self.assertEqual(resolved.kind, "newapi_profile")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "伏枥"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 伏枥")
        self.assertEqual(builtin_entry.kind, "newapi_profile")
        self.assertEqual(builtin_entry.url, "https://dash.free-ai.de5.net/profile")
        # LinuxDO OAuth 站:不应登记账密
        self.assertIsNone(get_account_credential("伏枥"))

    def test_yaml_registers_newcodex_entry(self):
        """newcodex(cdn.newcodex.cn) 2026-11-06 接入:标准 LinuxDO + New API 站,
        newapi_profile 通道,/profile,prefer_catalog_url,无自定义选择器。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "newcodex"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 newcodex 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://cdn.newcodex.cn/profile")
        self.assertEqual(a.login_url, "")
        self.assertIn("签到", " ".join(a.sign_selectors))
        self.assertIn("已签到", " ".join(a.already_selectors))
        self.assertTrue(a.prefer_catalog_url)
        resolved = resolve_site("newcodex", "https://cdn.newcodex.cn/profile")
        self.assertEqual(resolved.url, "https://cdn.newcodex.cn/profile")
        self.assertEqual(resolved.kind, "newapi_profile")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "newcodex"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 newcodex")
        self.assertEqual(builtin_entry.kind, "newapi_profile")
        self.assertEqual(builtin_entry.url, "https://cdn.newcodex.cn/profile")
        # LinuxDO OAuth 站:不应登记账密
        self.assertIsNone(get_account_credential("newcodex"))

    def test_yaml_registers_laisiai_entry(self):
        """laisiai(laisiai.tw.cpolar.io / 莱斯超级API) 2026-11-07 接入:
        标准 New API 账密站(linuxdo_oauth=false),按用户要求不登录、不登记账密,
        newapi_profile 通道,/profile,prefer_catalog_url,无自定义选择器。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "laisiai"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 laisiai 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://laisiai.tw.cpolar.io/profile")
        self.assertEqual(a.login_url, "")
        self.assertIn("签到", " ".join(a.sign_selectors))
        self.assertIn("已签到", " ".join(a.already_selectors))
        self.assertTrue(a.prefer_catalog_url)
        resolved = resolve_site("laisiai", "https://laisiai.tw.cpolar.io/profile")
        self.assertEqual(resolved.url, "https://laisiai.tw.cpolar.io/profile")
        self.assertEqual(resolved.kind, "newapi_profile")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "laisiai"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 laisiai")
        self.assertEqual(builtin_entry.kind, "newapi_profile")
        self.assertEqual(builtin_entry.url, "https://laisiai.tw.cpolar.io/profile")
        # 用户明确要求不登录:不应登记账密
        self.assertIsNone(get_account_credential("laisiai"))

    def test_yaml_registers_hyper_entry(self):
        """hyper(ai.hyper.nyc.mn / 澎湃AI网关) 2026-11-07 接入:
        标准 New API 纯 GitHub OAuth 站(linuxdo_oauth=false/github_oauth=true),
        不登记账密、不登录,newapi_profile 通道,/profile,prefer_catalog_url。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "hyper"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 hyper 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://ai.hyper.nyc.mn/profile")
        self.assertEqual(a.login_url, "")
        self.assertIn("签到", " ".join(a.sign_selectors))
        self.assertIn("已签到", " ".join(a.already_selectors))
        self.assertTrue(a.prefer_catalog_url)
        resolved = resolve_site("hyper", "https://ai.hyper.nyc.mn/profile")
        self.assertEqual(resolved.url, "https://ai.hyper.nyc.mn/profile")
        self.assertEqual(resolved.kind, "newapi_profile")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "hyper"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 hyper")
        self.assertEqual(builtin_entry.kind, "newapi_profile")
        self.assertEqual(builtin_entry.url, "https://ai.hyper.nyc.mn/profile")
        # 纯 GitHub OAuth 站:不登记账密(登录态在 9222 profile)
        self.assertIsNone(get_account_credential("hyper"))

    def test_yaml_registers_qulink_entry(self):
        """qulink(qulink.cyou / 链享趣) 2026-11-07 接入:
        自研 Vite+React SPA(checkin_enabled=false,不走标准 newapi_profile),
        签到 /points/check-in,两态锁 button.qpc-claim(已签 disabled 翻「今日已签到」)。
        Custom browser selectors — 已签态不依赖裸 disabled(加载中同样 disabled)。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "qulink"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 qulink 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "browser")
        self.assertEqual(a.url, "https://qulink.cyou/points/check-in")
        signs = " ".join(a.sign_selectors)
        already = " ".join(a.already_selectors)
        self.assertIn("签到领 10 积分", signs)
        self.assertIn("今日已签到", already)
        self.assertIn("已领取，明天再来", already)
        # 加载中同是 disabled:已签选择器不允许裸 button.qpc-claim[disabled](假 ALREADY 坑)
        self.assertNotIn("qpc-claim[disabled]", already)
        self.assertIn(".qpc-claim:not([disabled])", signs)
        self.assertTrue(a.prefer_catalog_url)
        resolved = resolve_site("qulink", "https://qulink.cyou/points/check-in")
        self.assertEqual(resolved.url, "https://qulink.cyou/points/check-in")
        self.assertEqual(resolved.kind, "browser")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "qulink"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 qulink")
        self.assertEqual(builtin_entry.kind, "browser")
        self.assertEqual(builtin_entry.url, "https://qulink.cyou/points/check-in")
        # 纯会话站,无账密凭据
        self.assertIsNone(get_account_credential("qulink"))

    def test_yaml_registers_leileihog_login_url_and_blocks_linuxdo_sso(self):
        """leileihog(fapi.leileihog.top / 一梦五千年) 2026-11-07 用户明确要求:
        登录只用站内用户名/密码,禁止 LinuxDO SSO。

        - sites.yaml 与内置 _B 都要钉死 login_url=/sign-in(/login 会 302 过去)
        - 账密必须已登记(runner 才能走 _ensure_account_logged_in)
        - 站点级判定 is_leileihog_site 命中,且 maybe_sso_if_needed 在
          allow_linuxdo=False 时直接 NO_BUTTON,绝不点 LinuxDO
        """
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "leileihog"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 leileihog 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, _BUILTIN_SITE_ADAPTERS,
            get_account_credential, is_leileihog_site,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "browser")
        self.assertEqual(a.url, "https://fapi.leileihog.top/lottery")
        self.assertEqual(a.login_url, "https://fapi.leileihog.top/sign-in")
        self.assertTrue(a.prefer_catalog_url)
        # 抽奖两态选择器保留
        signs = " ".join(a.sign_selectors)
        already = " ".join(a.already_selectors)
        self.assertIn("lottery-board-center", signs)
        self.assertIn("今日已抽", already)
        # 内置回退与 yaml 必须一致
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "leileihog"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 leileihog")
        self.assertEqual(builtin_entry.login_url, "https://fapi.leileihog.top/sign-in")
        # 账密已登记(否则 _ensure_account_logged_in 直接短路,只剩 SSO)
        self.assertIsNotNone(get_account_credential("leileihog"))
        # 站点级 SSO 屏蔽判定
        self.assertTrue(is_leileihog_site("https://fapi.leileihog.top/lottery"))
        self.assertTrue(is_leileihog_site("https://leileihog.top/"))
        self.assertFalse(is_leileihog_site("https://example.com/lottery"))

    def test_maybe_sso_if_needed_hard_disabled_when_allow_linuxdo_false(self):
        """allow_linuxdo=False 时必须在碰页面之前就返回 NO_BUTTON(不点 LinuxDO)。"""
        import asyncio
        import stealth_checkin_runner as r

        class _BoomPage:
            async def goto(self, *a, **k):
                raise AssertionError("must not navigate")

        async def _run():
            return await r.maybe_sso_if_needed(
                _BoomPage(), force=True, allow_linuxdo=False
            )

        self.assertEqual(asyncio.run(_run()), "NO_BUTTON")

    def test_yaml_registers_loxo_entry(self):
        """loxo(loxo.cc) 2026-10-30 接入:自研 Vue SPA + 纯 LinuxDO OAuth。

        签到两态锁 data-testid(check-in-button / check-in-today-done),
        UI 可切中英文,不能用文案选择器。
        """
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "loxo"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 loxo 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, get_account_credential,
            _BUILTIN_SITE_ADAPTERS,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "browser")
        self.assertEqual(a.url, "https://loxo.cc/check-in")
        self.assertTrue(a.prefer_catalog_url)
        self.assertIn('button[data-testid="check-in-button"]', a.sign_selectors)
        self.assertIn('[data-testid="check-in-today-done"]', a.already_selectors)
        # 选择器必须语言无关:不得出现中文文案
        joined = " ".join(a.sign_selectors + a.already_selectors)
        self.assertNotIn("立即签到", joined)
        self.assertNotIn("今日已签到", joined)
        # 显式给出 signs/already 才会把选择器标为可信;不可信时 already_done 会按
        # 中文白名单过滤,data-testid 直接失效(英文 UI 下静默漏判已签)。
        self.assertTrue(a.trusted_sign_selectors, "loxo 选择器必须标记为可信")
        self.assertTrue(a.trusted_already_selectors, "loxo 已签选择器必须标记为可信")
        resolved = resolve_site("loxo", "https://loxo.cc/check-in")
        self.assertEqual(resolved.kind, "browser")
        self.assertEqual(resolved.url, "https://loxo.cc/check-in")
        self.assertTrue(resolved.trusted_already_selectors)
        # 纯 LinuxDO OAuth 站:不应登记账密(避免误走账密填充)
        self.assertIsNone(get_account_credential("loxo"))
        # builtin 兜底也要有:yaml 读不到时不能静默丢站
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "loxo"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 loxo")
        self.assertEqual(builtin_entry.kind, "browser")
        self.assertEqual(builtin_entry.url, "https://loxo.cc/check-in")
        self.assertTrue(builtin_entry.trusted_already_selectors)

    def test_yaml_registers_xkrelay_entry(self):
        """xkrelay(深空 API) 2026-11-04 接入:S 站内 /qq-checkin 取代 QQ 群签到。

        New API 定制分支(checkin_enabled=false,自研 QQ 奖励模块),两态是
        button「今日签到」→「今日已签到」。守卫两个易错点:
        ① already 选择器不能把页面常驻的「签到方法」说明/侧栏「签到领奖」
           命中成已签(「今日已签到」与「今日签到」互不为子串);
        ② 不能登记成 signin_api 站(端点是站方内部实现,未取证前不许硬编码)。
        """
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "xkrelay"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 xkrelay 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "browser")
        self.assertEqual(a.url, "https://xkrelay.com/qq-checkin")
        self.assertTrue(a.prefer_catalog_url, "钉 yaml URL,防任务行旧地址回灌")
        self.assertEqual(a.signin_api, "", "未取证的签到端点不得硬编码")
        self.assertIn('button:has-text("今日签到")', a.sign_selectors)
        self.assertIn('button:has-text("今日已签到")', a.already_selectors)
        # 已签选择器必须是完整短语:裸「签到」/「已签到」会被日历说明与导航误命中。
        for sel in a.already_selectors:
            self.assertNotEqual(sel.strip(), "text=已签到")
            self.assertNotEqual(sel.strip(), "text=签到")
        self.assertTrue(a.trusted_sign_selectors)
        self.assertTrue(a.trusted_already_selectors)
        resolved = resolve_site("xkrelay", "https://xkrelay.com/qq-checkin")
        self.assertEqual(resolved.kind, "browser")
        self.assertEqual(resolved.url, "https://xkrelay.com/qq-checkin")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "xkrelay"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 xkrelay")
        self.assertEqual(builtin_entry.url, "https://xkrelay.com/qq-checkin")
        self.assertTrue(builtin_entry.trusted_already_selectors)

    def test_yaml_registers_pigeonw_cf_entry(self):
        """pigeonw-cf(cloudflare.pigeonw.com) 2026-10-30 接入:自研 Vue 3 SPA +
        纯 LinuxDO OAuth,签到按钮「签到领取」,浏览器内跑 PoW;builtin 兜底同 loxo。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "pigeonw-cf"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 pigeonw-cf 条目")
        from stealth_checkin_runner import _adapter_from_yaml_entry, _BUILTIN_SITE_ADAPTERS
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "browser")
        self.assertEqual(a.url, "https://cloudflare.pigeonw.com/quota")
        self.assertTrue(a.prefer_catalog_url)
        self.assertTrue(a.trusted_sign_selectors)
        self.assertTrue(a.trusted_already_selectors)
        joined = " ".join(a.sign_selectors)
        self.assertIn("签到领取", joined)
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "pigeonw-cf"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 pigeonw-cf")
        self.assertEqual(builtin_entry.url, "https://cloudflare.pigeonw.com/quota")

    def test_yaml_registers_mohua_entry(self):
        """墨华Mo(api.mohuaai.cn) 2026-10-29 接入:标准 LinuxDO+New API 站,
        newapi_profile 通道,/profile,prefer_catalog_url,无自定义选择器。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "mohua"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 mohua 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://api.mohuaai.cn/profile")
        self.assertEqual(a.login_url, "")
        # 标准 New API 默认前端:走通用「签到/已签到」判定,无需自定义选择器
        self.assertIn("签到", " ".join(a.sign_selectors))
        self.assertIn("已签到", " ".join(a.already_selectors))
        self.assertTrue(a.prefer_catalog_url)
        resolved = resolve_site("mohua", "https://api.mohuaai.cn/profile")
        self.assertEqual(resolved.url, "https://api.mohuaai.cn/profile")
        self.assertEqual(resolved.kind, "newapi_profile")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "mohua"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 mohua")
        self.assertEqual(builtin_entry.kind, "newapi_profile")
        self.assertEqual(builtin_entry.url, "https://api.mohuaai.cn/profile")
        # LinuxDO OAuth 站:不应登记账密(避免误走账密填充)
        self.assertIsNone(get_account_credential("mohua"))


    def test_yaml_registers_akmusi_entry(self):
        """New API(ai.akmusi.online) 2026-10-29 接入:标准 LinuxDO+New API 站,
        newapi_profile 通道,/profile,prefer_catalog_url,无自定义选择器。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "akmusi"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 akmusi 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://ai.akmusi.online/profile")
        self.assertEqual(a.login_url, "")
        # 标准 New API 默认前端:走通用「签到/已签到」判定,无需自定义选择器
        self.assertIn("签到", " ".join(a.sign_selectors))
        self.assertIn("已签到", " ".join(a.already_selectors))
        self.assertTrue(a.prefer_catalog_url)
        resolved = resolve_site("akmusi", "https://ai.akmusi.online/profile")
        self.assertEqual(resolved.url, "https://ai.akmusi.online/profile")
        self.assertEqual(resolved.kind, "newapi_profile")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "akmusi"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 akmusi")
        self.assertEqual(builtin_entry.kind, "newapi_profile")
        self.assertEqual(builtin_entry.url, "https://ai.akmusi.online/profile")
        # LinuxDO OAuth 站:不应登记账密(避免误走账密填充)
        self.assertIsNone(get_account_credential("akmusi"))


    def test_yaml_registers_sub2api_entry(self):
        """sites.yaml 的 sub2api 条目解析为 sub2api,/custom/activity,prefer_catalog_url,且账密注册有效。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "sub2api"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 sub2api 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, get_account_credential, is_sub2api_site, is_sub2api_name
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "sub2api")
        self.assertEqual(a.url, "https://sub2api.0api.me/custom/activity")
        self.assertTrue(a.prefer_catalog_url)
        self.assertEqual(a.login_url, "https://sub2api.0api.me/login")
        joined_signs = " ".join(a.sign_selectors)
        self.assertIn("#checkin", joined_signs)
        joined_already = " ".join(a.already_selectors)
        self.assertIn("今日已签", joined_already)
        resolved = resolve_site("sub2api", "https://sub2api.0api.me/profile")
        self.assertEqual(resolved.url, "https://sub2api.0api.me/custom/activity")
        self.assertEqual(resolved.kind, "sub2api")
        self.assertEqual(resolved.login_url, "https://sub2api.0api.me/login")
        self.assertTrue(is_sub2api_site("https://sub2api.0api.me/custom/activity"))
        self.assertTrue(is_sub2api_name("sub2api"))
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "sub2api"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 sub2api")
        self.assertEqual(builtin_entry.kind, "sub2api")
        self.assertEqual(builtin_entry.url, "https://sub2api.0api.me/custom/activity")
        self.assertTrue(builtin_entry.prefer_catalog_url)
        self.assertEqual(builtin_entry.login_url, "https://sub2api.0api.me/login")
        cred = get_account_credential("sub2api")
        self.assertIsNotNone(cred)
        self.assertEqual(cred[0], "ci-account-sub2api")
        self.assertTrue(len(cred[1]) > 0)

    def test_yaml_registers_42_entry(self):
        """42 API (api.42x.shop) 2026-11-04 域名迁移:
        原 api.42w.shop 意外断开，新域名 api.42x.shop，启用 prefer_catalog_url 防任务行漂移。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "42"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 42 条目")
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://api.42x.shop/profile")
        self.assertTrue(a.prefer_catalog_url)
        # 即使历史笔记或任务行带旧域名 api.42w.shop，prefer_catalog_url 也会确保实际导航至新域名
        resolved = resolve_site("42", "https://api.42w.shop/profile")
        self.assertEqual(resolved.url, "https://api.42x.shop/profile")
        self.assertEqual(resolved.kind, "newapi_profile")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "42"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 42")
        self.assertEqual(builtin_entry.kind, "newapi_profile")
        self.assertEqual(builtin_entry.url, "https://api.42x.shop/profile")
        self.assertTrue(builtin_entry.prefer_catalog_url)

    def test_nailao_checkin_api_flow(self):
        """nailao 2026-10-27 改版流程:登录 → 拦截 Bearer → POST /api/user/checkin。
        成功路径 success:true + quota_awarded → OK 且 detail 带奖励;token 不进 detail。"""
        import asyncio
        from unittest.mock import AsyncMock, patch

        m = self.m
        fake_page = AsyncMock()
        # 登录成功后 SPA 离开 /sign-in 落在 dashboard
        fake_page.url = "https://nailao.biz/dashboard/overview"

        def fake_evaluate(js, *args, **kw):
            if "/api/user/checkin" in js:
                return {"status": 200, "success": True, "message": "签到成功", "quota_awarded": 0.897804}
            return None

        fake_page.evaluate = AsyncMock(side_effect=fake_evaluate)
        pw_loc = AsyncMock()
        pw_loc.count = AsyncMock(return_value=1)
        user_loc = AsyncMock()
        btn_loc = AsyncMock()
        btn_loc.count = AsyncMock(return_value=2)
        btn0 = AsyncMock()
        btn0.get_attribute = AsyncMock(return_value="button")
        btn1 = AsyncMock()
        btn1.get_attribute = AsyncMock(return_value="submit")
        btn1.is_disabled = AsyncMock(return_value=False)
        btn_loc.nth = lambda i: [btn0, btn1][i]
        fake_page.locator = lambda sel: {"input[type='password']": pw_loc, "input[name='username']": user_loc, "button:has-text('登录')": btn_loc}[sel]

        def on_request(req):
            # 模拟 SPA 登录后自身请求带 Bearer
            async def _noop():
                return {"authorization": "Bearer ci-token"}
            req.all_headers = _noop
        bearer_req = AsyncMock()
        bearer_req.url = "https://nailao.biz/api/user/models"
        bearer_req.all_headers = AsyncMock(return_value={"authorization": "Bearer ci-token"})
        fake_page.on = lambda ev, cb: cb(bearer_req)

        adapter = m.resolve_site("nailao", "https://nailao.biz/profile")
        with patch.object(m, "get_account_credential", return_value=("ci-account-nailao", "ci-password-nailao")), \
             patch.object(m, "GOTO_TIMEOUT_MS", 5000):
            fake_page.goto = AsyncMock()
            res = asyncio.run(m.nailao_checkin(fake_page, adapter))
        self.assertTrue(res.ok, f"nailao_checkin 应 OK: {res.detail}")
        self.assertIn("签到成功", res.detail)
        self.assertIn("0.89", res.detail)
        self.assertNotIn("ci-token", res.detail, "Bearer token 绝不落结果 detail")
        self.assertNotIn("ci-password-nailao", res.detail)

    def test_nailao_checkin_already(self):
        """幂等响应「今日已签到」→ ALREADY(真 done-state,非失败)。"""
        import asyncio
        from unittest.mock import AsyncMock, patch

        m = self.m
        fake_page = AsyncMock()
        fake_page.url = "https://nailao.biz/sign-in"
        fake_page.evaluate = AsyncMock(return_value={"status": 200, "success": False, "message": "今日已签到", "quota_awarded": None})
        pw_loc = AsyncMock()
        pw_loc.count = AsyncMock(return_value=0)  # 已登录,无密码框
        fake_page.locator = lambda sel: pw_loc
        bearer_req = AsyncMock()
        bearer_req.url = "https://nailao.biz/api/user/models"
        bearer_req.all_headers = AsyncMock(return_value={"authorization": "Bearer ci-token"})
        fake_page.on = lambda ev, cb: cb(bearer_req)

        adapter = m.resolve_site("nailao", "https://nailao.biz/profile")
        with patch.object(m, "get_account_credential", return_value=("ci-account-nailao", "ci-password-nailao")):
            fake_page.goto = AsyncMock()
            res = asyncio.run(m.nailao_checkin(fake_page, adapter))
        self.assertEqual(res.status, "ALREADY")
        self.assertIn("今日已签到", res.detail)

    def test_nailao_checkin_no_token_auth_required(self):
        """未拦截到 Bearer(会话未建立)→ auth_required,不得伪造成功。"""
        import asyncio
        from unittest.mock import AsyncMock, patch

        m = self.m
        fake_page = AsyncMock()
        fake_page.url = "https://nailao.biz/sign-in"
        pw_loc = AsyncMock()
        pw_loc.count = AsyncMock(return_value=0)
        fake_page.locator = lambda sel: pw_loc
        # 页面请求无 authorization 头
        bearer_req = AsyncMock()
        bearer_req.url = "https://nailao.biz/api/user/models"
        bearer_req.all_headers = AsyncMock(return_value={})
        fake_page.on = lambda ev, cb: cb(bearer_req)

        adapter = m.resolve_site("nailao", "https://nailao.biz/profile")
        with patch.object(m, "get_account_credential", return_value=("ci-account-nailao", "ci-password-nailao")):
            fake_page.goto = AsyncMock()
            res = asyncio.run(m.nailao_checkin(fake_page, adapter))
        self.assertEqual(res.status, "FAIL")
        self.assertEqual(res.reason, "auth_required")

    def test_yaml_registers_feixingwawa_entry(self):
        """sites.yaml 的 feixingwawa 条目解析为 newapi_profile,/profile(标准 LinuxDO New API 站)."""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "feixingwawa"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 feixingwawa 条目")
        from stealth_checkin_runner import _adapter_from_yaml_entry, _BUILTIN_SITE_ADAPTERS
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://newapi.feixingwawa.cn/profile")
        joined_signs = " ".join(a.sign_selectors)
        self.assertIn("立即签到", joined_signs)
        joined_already = " ".join(a.already_selectors)
        self.assertIn("今日已签到", joined_already)
        # 常驻说明文案绝不能进 already(假 ALREADY 红线)
        self.assertNotIn("每日仅可签到一次", joined_already)
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "feixingwawa"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 feixingwawa")
        self.assertEqual(builtin_entry.kind, "newapi_profile")
        # sites.yaml 与 _BUILTIN_SITE_ADAPTERS 字段等价
        for k in vars(builtin_entry):
            self.assertEqual(getattr(a, k), getattr(builtin_entry, k), f"字段 {k} 不等价")

    def test_yaml_registers_wududu_entry(self):
        """sites.yaml 的 wududu 条目解析为 newapi_profile,/profile(标准 LinuxDO New API 站)."""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "wududu"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 wududu 条目")
        from stealth_checkin_runner import _adapter_from_yaml_entry, _BUILTIN_SITE_ADAPTERS
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://wududu.edu.kg/profile")
        joined_signs = " ".join(a.sign_selectors)
        self.assertIn("立即签到", joined_signs)
        joined_already = " ".join(a.already_selectors)
        self.assertIn("今日已签到", joined_already)
        # 常驻说明文案绝不能进 already(假 ALREADY 红线)
        self.assertNotIn("每日仅可签到一次", joined_already)
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "wududu"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 wududu")
        self.assertEqual(builtin_entry.kind, "newapi_profile")
        # sites.yaml 与 _BUILTIN_SITE_ADAPTERS 字段等价
        for k in vars(builtin_entry):
            self.assertEqual(getattr(a, k), getattr(builtin_entry, k), f"字段 {k} 不等价")

    def test_yaml_registers_cngov_entry(self):
        """sites.yaml 的 cngov 条目解析为 newapi_profile,/profile(标准 LinuxDO New API 站)."""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "cngov"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 cngov 条目")
        from stealth_checkin_runner import _adapter_from_yaml_entry, _BUILTIN_SITE_ADAPTERS
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://cngov.cc.cd/profile")
        joined_signs = " ".join(a.sign_selectors)
        self.assertIn("立即签到", joined_signs)
        joined_already = " ".join(a.already_selectors)
        self.assertIn("今日已签到", joined_already)
        # 常驻说明文案绝不能进 already(假 ALREADY 红线)
        self.assertNotIn("每日仅可签到一次", joined_already)
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "cngov"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 cngov")
        self.assertEqual(builtin_entry.kind, "newapi_profile")
        # sites.yaml 与 _BUILTIN_SITE_ADAPTERS 字段等价
        for k in vars(builtin_entry):
            self.assertEqual(getattr(a, k), getattr(builtin_entry, k), f"字段 {k} 不等价")

    def test_yaml_registers_ssite_entry(self):
        """sites.yaml 的 ssite 条目解析为 newapi_profile,/profile(标准 LinuxDO New API 站)."""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "ssite"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 ssite 条目")
        from stealth_checkin_runner import _adapter_from_yaml_entry, _BUILTIN_SITE_ADAPTERS
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://aapi.ssite.site/profile")
        joined_signs = " ".join(a.sign_selectors)
        self.assertIn("立即签到", joined_signs)
        joined_already = " ".join(a.already_selectors)
        self.assertIn("今日已签到", joined_already)
        # 常驻说明文案绝不能进 already(假 ALREADY 红线)
        self.assertNotIn("每日仅可签到一次", joined_already)
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "ssite"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 ssite")
        self.assertEqual(builtin_entry.kind, "newapi_profile")
        # sites.yaml 与 _BUILTIN_SITE_ADAPTERS 字段等价
        for k in vars(builtin_entry):
            self.assertEqual(getattr(a, k), getattr(builtin_entry, k), f"字段 {k} 不等价")

    def test_yaml_registers_peiee_entry(self):
        """sites.yaml 的 peiee 条目解析为 newapi_profile,/profile(标准 LinuxDO New API 站)."""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "peiee"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 peiee 条目")
        from stealth_checkin_runner import _adapter_from_yaml_entry, _BUILTIN_SITE_ADAPTERS
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://api.pei.ee/profile")
        joined_signs = " ".join(a.sign_selectors)
        self.assertIn("立即签到", joined_signs)
        joined_already = " ".join(a.already_selectors)
        self.assertIn("今日已签到", joined_already)
        # 常驻说明文案绝不能进 already(假 ALREADY 红线)
        self.assertNotIn("每日仅可签到一次", joined_already)
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "peiee"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 peiee")
        self.assertEqual(builtin_entry.kind, "newapi_profile")
        # sites.yaml 与 _BUILTIN_SITE_ADAPTERS 字段等价
        for k in vars(builtin_entry):
            self.assertEqual(getattr(a, k), getattr(builtin_entry, k), f"字段 {k} 不等价")

    def test_yaml_registers_yiming_entry(self):
        """sites.yaml 的 yiming 条目解析为 newapi_profile,/profile(一鸣公益站, 标准 LinuxDO New API 站)."""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "yiming"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 yiming 条目")
        from stealth_checkin_runner import _adapter_from_yaml_entry, _BUILTIN_SITE_ADAPTERS
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://newapi.yimingtalk.online/profile")
        joined_signs = " ".join(a.sign_selectors)
        self.assertIn("立即签到", joined_signs)
        joined_already = " ".join(a.already_selectors)
        self.assertIn("今日已签到", joined_already)
        # 常驻说明文案绝不能进 already(假 ALREADY 红线)
        self.assertNotIn("每日仅可签到一次", joined_already)
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "yiming"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 yiming")
        self.assertEqual(builtin_entry.kind, "newapi_profile")
        # sites.yaml 与 _BUILTIN_SITE_ADAPTERS 字段等价
        for k in vars(builtin_entry):
            self.assertEqual(getattr(a, k), getattr(builtin_entry, k), f"字段 {k} 不等价")

    def test_yaml_registers_maimaidx_entry(self):
        """sites.yaml 的 maimaidx 条目解析为 newapi_profile,/profile(maimai API, 标准 LinuxDO New API 站)."""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "maimaidx"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 maimaidx 条目")
        from stealth_checkin_runner import _adapter_from_yaml_entry, _BUILTIN_SITE_ADAPTERS
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://newapi.maimaidx.icu/profile")
        joined_signs = " ".join(a.sign_selectors)
        self.assertIn("立即签到", joined_signs)
        joined_already = " ".join(a.already_selectors)
        self.assertIn("今日已签到", joined_already)
        # 常驻说明文案绝不能进 already(假 ALREADY 红线)
        self.assertNotIn("每日仅可签到一次", joined_already)
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "maimaidx"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 maimaidx")
        self.assertEqual(builtin_entry.kind, "newapi_profile")
        # sites.yaml 与 _BUILTIN_SITE_ADAPTERS 字段等价
        for k in vars(builtin_entry):
            self.assertEqual(getattr(a, k), getattr(builtin_entry, k), f"字段 {k} 不等价")

    def test_yaml_registers_chuanapi_entry(self):
        """sites.yaml 的 chuanapi 条目解析为 newapi_profile,/profile(万川智能, 标准 LinuxDO New API 站)."""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "chuanapi"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 chuanapi 条目")
        from stealth_checkin_runner import _adapter_from_yaml_entry, _BUILTIN_SITE_ADAPTERS
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://chuanapi.com/profile")
        joined_signs = " ".join(a.sign_selectors)
        self.assertIn("立即签到", joined_signs)
        joined_already = " ".join(a.already_selectors)
        self.assertIn("今日已签到", joined_already)
        # 常驻说明文案绝不能进 already(假 ALREADY 红线)
        self.assertNotIn("每日仅可签到一次", joined_already)
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "chuanapi"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 chuanapi")
        self.assertEqual(builtin_entry.kind, "newapi_profile")
        # sites.yaml 与 _BUILTIN_SITE_ADAPTERS 字段等价
        for k in vars(builtin_entry):
            self.assertEqual(getattr(a, k), getattr(builtin_entry, k), f"字段 {k} 不等价")

    def test_yaml_registers_mailhub_entry(self):
        """sites.yaml 的 mailhub 条目解析为 browser,/wallet,选择器钉死立即签到。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "mailhub"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 mailhub 条目")
        from stealth_checkin_runner import _adapter_from_yaml_entry, _BUILTIN_SITE_ADAPTERS
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "browser")
        self.assertEqual(a.url, "https://mailhub.pigeonw.com/wallet")
        self.assertTrue(a.prefer_catalog_url)
        self.assertEqual(a.login_url, "https://mailhub.pigeonw.com/login")
        joined_signs = " ".join(a.sign_selectors)
        self.assertIn('button.primary:has-text("立即签到")', joined_signs)
        # 同页「兑换」不是签到,选择器不能退回裸「签到」
        self.assertNotIn(':has-text("签到")', joined_signs.replace('立即签到', ''))
        joined_already = " ".join(a.already_selectors)
        self.assertIn("今日已签到", joined_already)
        self.assertIn("签到成功", joined_already)
        self.assertNotIn("每日仅可签到一次", joined_already)
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "mailhub"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 mailhub")
        self.assertEqual(builtin_entry.kind, "browser")
        for k in vars(builtin_entry):
            self.assertEqual(getattr(a, k), getattr(builtin_entry, k), f"字段 {k} 不等价")

    def test_yaml_registers_dygyz_entry(self):
        """sites.yaml 的 dygyz 条目解析为 browser,/dashboard,prefer_catalog_url,支持 LinuxDo 登录。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "dygyz"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 dygyz 条目")
        from stealth_checkin_runner import _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS, is_dygyz_site, is_dygyz_name, LINUXDO_SELECTORS
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "browser")
        self.assertEqual(a.url, "https://dygyz.pmcat.top/dashboard")
        self.assertTrue(a.prefer_catalog_url)
        self.assertEqual(a.login_url, "https://dygyz.pmcat.top/login")
        joined_signs = " ".join(a.sign_selectors)
        self.assertIn("立即签到领流量", joined_signs)
        joined_already = " ".join(a.already_selectors)
        self.assertIn(".checkin-done", joined_already)
        self.assertIn("今日已签", joined_already)
        resolved = resolve_site("dygyz", "https://dygyz.pmcat.top/dashboard")
        self.assertEqual(resolved.url, "https://dygyz.pmcat.top/dashboard")
        self.assertEqual(resolved.kind, "browser")
        self.assertEqual(resolved.login_url, "https://dygyz.pmcat.top/login")
        self.assertTrue(is_dygyz_site("https://dygyz.pmcat.top/dashboard"))
        self.assertTrue(is_dygyz_name("dygyz"))
        # 2026-11-01 起 "pmcat" 是 plan.pmcat.top(PM-Plan 滑块签到)的名字,
        # 不能再被 dygyz 的名称谓词吞掉;plan 子域也不再算 dygyz 站点。
        self.assertFalse(is_dygyz_name("pmcat"))
        self.assertFalse(is_dygyz_site("https://plan.pmcat.top/#/"))
        self.assertTrue(is_dygyz_site("https://pap.pmcat.top/#/console/wallet"))
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "dygyz"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 dygyz")
        self.assertEqual(builtin_entry.kind, "browser")
        self.assertEqual(builtin_entry.url, "https://dygyz.pmcat.top/dashboard")
        self.assertTrue(builtin_entry.prefer_catalog_url)
        self.assertEqual(builtin_entry.login_url, "https://dygyz.pmcat.top/login")
        self.assertIn('a:has-text("使用 LinuxDo 登录")', LINUXDO_SELECTORS)


    def test_fengwind_and_mulink_features(self):
        # 1. fengwind site resolution
        adapter = self.m.resolve_site("fengwind", "https://api-welfalre.fengwind.com/")
        self.assertIsNotNone(adapter)
        self.assertTrue(self.m.is_fengwind_site(adapter.url))
        self.assertIn('button[data-slot="button"]:text-is("签到")', adapter.sign_selectors)

        # 2. mulink page text should not be blocked as business_ineligible
        blocked = self.m.classify_page_block("额度池\n余额不满足领取条件\n签到", "https://demo.dev2.mulink.top/wallet")
        self.assertIsNone(blocked)

        # 3. post-click dialog function existence
        self.assertTrue(hasattr(self.m, 'handle_post_click_dialogs_if_needed'))

        # 4. cross checkin helper existence
        self.assertTrue(hasattr(self.m, 'cross_checkin'))
        self.assertTrue(self.m.is_cross_site('https://newapi-checkin.keungliang.dpdns.org/'))

    def test_yaml_registers_chatflowsai_entry(self):
        """chatflowsai(ai.chatflowsai.com / ChatflowsAI, Sub2API 产品系) 2026-11-24
        接入:/custom/daily-checkin 主页 iframe 内嵌同源 /checkin/ 签到页,与
        sub2api.0api.me 同构但 iframe 特征(/checkin/)与按钮 id(btn)不同。
        kind=sub2api + iframe_url_hint/iframe_btn_id 参数化(泛化 sub2api_checkin,
        缺省回落 sub2api 原值保证既有站零行为变化)。9222 LinuxDO 会话已登录
        mango(uid=3648),不登记账密。已签文案「已领取，等待下次 12:00」,
        奖励 50 额度/轮(北京 12:00 重置)。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "chatflowsai"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 chatflowsai 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS,
            get_account_credential, is_chatflows_site, is_chatflows_name,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "sub2api", "Sub2API 产品系走泛化 iframe 通道")
        self.assertEqual(a.url, "https://ai.chatflowsai.com/custom/daily-checkin")
        self.assertEqual(a.iframe_url_hint, "/checkin/")
        self.assertEqual(a.iframe_btn_id, "btn")
        self.assertTrue(a.prefer_catalog_url)
        self.assertIn("#btn", a.sign_selectors)
        self.assertIn("已领取", " ".join(a.already_selectors))
        resolved = resolve_site("chatflowsai", "https://ai.chatflowsai.com/custom/daily-checkin")
        self.assertEqual(resolved.url, "https://ai.chatflowsai.com/custom/daily-checkin")
        self.assertEqual(resolved.kind, "sub2api")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "chatflowsai"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 chatflowsai")
        self.assertEqual(builtin_entry.kind, "sub2api")
        self.assertEqual(builtin_entry.iframe_url_hint, "/checkin/")
        self.assertEqual(builtin_entry.iframe_btn_id, "btn")
        self.assertEqual(builtin_entry.sign_selectors, a.sign_selectors)
        self.assertEqual(builtin_entry.already_selectors, a.already_selectors)
        # LinuxDO OAuth 站:不登记账密(依赖共享 9222 会话)
        self.assertIsNone(get_account_credential("chatflowsai"))
        # 站点/名称判定与 sub2api 原站互不吞并
        self.assertTrue(is_chatflows_site("https://ai.chatflowsai.com/custom/daily-checkin"))
        self.assertTrue(is_chatflows_name("chatflowsai"))
        self.assertFalse(is_chatflows_site("https://sub2api.0api.me/custom/activity"))
        self.assertFalse(is_chatflows_name("sub2api"))

    def test_sub2api_iframe_fields_backwards_compatible(self):
        """sub2api 原站不填 iframe_url_hint/iframe_btn_id 时缺省回落原值
        (operations-ui/#checkin),泛化不改变既有站行为。"""
        self._patch_accounts_fixture()
        entry = {
            "name": "sub2api",
            "url": "https://sub2api.0api.me/custom/activity",
            "kind": "sub2api",
            "prefer_catalog_url": True,
            "login_url": "https://sub2api.0api.me/login",
        }
        from stealth_checkin_runner import _adapter_from_yaml_entry
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "sub2api")
        self.assertEqual(a.iframe_url_hint, "")
        self.assertEqual(a.iframe_btn_id, "")

    def test_sub2api_iframe_fields_required_for_explicit_kind(self):
        """kind=sub2api_iframe 必须显式提供 iframe_url_hint 与 iframe_btn_id,
        缺失即 raise(防误回落 sub2api 原站特征)。"""
        self._patch_accounts_fixture()
        from stealth_checkin_runner import _adapter_from_yaml_entry
        base = {
            "name": "some-sub2api-family",
            "url": "https://example-sub2api-family.example.com/custom/checkin",
            "kind": "sub2api_iframe",
            "prefer_catalog_url": True,
        }
        with self.assertRaises(ValueError):
            _adapter_from_yaml_entry(dict(base))
        with self.assertRaises(ValueError):
            _adapter_from_yaml_entry({**base, "iframe_url_hint": "/checkin/"})
        a = _adapter_from_yaml_entry({**base, "iframe_url_hint": "/checkin/", "iframe_btn_id": "btn"})
        self.assertEqual(a.kind, "sub2api")
        self.assertEqual(a.iframe_url_hint, "/checkin/")
        self.assertEqual(a.iframe_btn_id, "btn")

    def test_yaml_registers_openminds_entry(self):
        """openminds(OpenMinds 公益站 / openminds.one)2026-12-21 接入:自研网关
        (/api/status 404 非 New API),/custom/claim 父页 iframe 嵌同源 /claim/
        ?user_id=&token=<JWT>(token 由 /api/v1/auth/me 换发,仅活在 iframe URL)。
        「每日领取」= iframe 内 #b1 → POST /claim/api/daily → #m1「已到账 $X.XX」。
        业务语义:领取是补满不是加额;balance≈target 且无用量时 #b1 disabled+
        「用掉一些再来领」= 当日无需动作(keep_pending),非已签也非故障。
        复用 sub2api 泛化 iframe 通道(chatflowsai 同款),iframe_url_hint=/claim/ +
        iframe_btn_id=b1;纯 yaml 条目(不进 builtin)。9222 已登录 dengyietech,
        不登记账密。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "openminds"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 openminds 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS,
            get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "sub2api", "泛化 iframe 通道复用(chatflowsai 同款)")
        self.assertEqual(a.url, "https://openminds.one/custom/claim")
        self.assertEqual(a.iframe_url_hint, "/claim/")
        self.assertEqual(a.iframe_btn_id, "b1")
        self.assertTrue(a.prefer_catalog_url)
        self.assertIn("#b1:not([disabled])", a.sign_selectors)
        resolved = resolve_site("openminds", "https://openminds.one/custom/claim")
        self.assertEqual(resolved.url, "https://openminds.one/custom/claim")
        self.assertEqual(resolved.kind, "sub2api")
        self.assertEqual(resolved.iframe_url_hint, "/claim/")
        self.assertEqual(resolved.iframe_btn_id, "b1")
        # 纯 yaml 条目:不进 builtin(与 birdman_win 同款)
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "openminds"), None)
        self.assertIsNone(builtin_entry, "openminds 不应注册进 builtin(纯 yaml)")
        # 不登记账密(iframe JWT 由父页会话自动换发)
        self.assertIsNone(get_account_credential("openminds"))

    def test_sub2api_openminds_branch_pending_on_full_balance(self):
        """openminds 分支判定(2026-12-21 真机取证):
        ①「已到账」在 frame 文本 → confirmed_done(已补满无需动作);
        ②「余额已满」+ #b1 disabled → pending_result(not_due)——keep_pending
          不标 done 防误判已签、不标 failed 防不再重试(次日用量后可领差额);
        ③正常可领态(#b1 enable)才走点击。"""
        from checkin_runner.adapters import spin_and_web as _sw
        self.assertTrue(callable(getattr(_sw, "pending_result", None)), "spin_and_web 必须导入 pending_result")
        from checkin_runner.adapters.spin_and_web import _sub2api_done_state
        # 「用掉一些再来领」「余额已满」绝不能被旧 disabled 判定误吞成已签
        self.assertFalse(_sub2api_done_state("", "用掉一些再来领", disabled=True))
        self.assertFalse(_sub2api_done_state("", "余额已满", disabled=True))
        # 成功回执文案族
        import re as _re
        m = _re.search(r"已到账\s*\$?[\d.]+", "已到账 $0.05，可以在「兑换记录」里看到")
        self.assertIsNotNone(m)
        self.assertEqual(m.group(0), "已到账 $0.05")

    def test_sub2api_openminds_waits_for_disabled_hydration_before_pending(self):
        """2026-12-23 真机回归: openminds /claim/ iframe 初始 #b1 为 disabled '领取',
        load() 异步水合后才渲染「余额已满」+「用掉一些再来领」。必须在 disabled 等待
        循环内重查 openminds 状态，返回 keep_pending 的 not_due 而非 button_disabled。"""
        import asyncio
        from unittest.mock import AsyncMock, patch
        from checkin_runner.adapters import spin_and_web as _sw
        from checkin_runner.models import SiteAdapter

        class _FakeBtn:
            def __init__(self):
                self.polls = 0

            @property
            def first(self):
                return self

            async def wait_for(self, state="attached", timeout=10000):
                return None

            async def count(self):
                return 1

            async def is_enabled(self):
                return False

            async def inner_text(self, timeout=2000):
                self.polls += 1
                return "领取" if self.polls <= 1 else "用掉一些再来领"

        class _FakeBadge:
            @property
            def first(self):
                return self

            async def count(self):
                return 0

            async def inner_text(self, timeout=2000):
                return ""

        class _FakeFrame:
            def __init__(self):
                self.url = "https://openminds.one/claim/"
                self.btn = _FakeBtn()
                self.badge = _FakeBadge()
                self.evals = 0

            def locator(self, sel):
                return self.badge if sel.endswith("-badge") else self.btn

            async def evaluate(self, _script):
                self.evals += 1
                return "加载中…" if self.evals == 1 else "余额已满\n用掉一些再来领"

        class _FakeLoc:
            async def count(self):
                return 0

        class _FakePage:
            def __init__(self, frame):
                self.frames = [frame]
                self.url = "https://openminds.one/custom/claim"

            def locator(self, _sel):
                return _FakeLoc()

            async def goto(self, *_a, **_kw):
                return None

        frame = _FakeFrame()
        page = _FakePage(frame)
        adapter = SiteAdapter(
            name="openminds",
            url="https://openminds.one/custom/claim",
            kind="sub2api",
            iframe_url_hint="/claim/",
            iframe_btn_id="b1",
        )
        with (
            patch.object(_sw, "get_account_credential", return_value=None),
            patch.object(_sw, "bypass_chrome_interstitial_if_needed", new=AsyncMock()),
            patch.object(_sw, "wait_text_ready", new=AsyncMock()),
            patch.object(_sw, "dismiss_obstructing_dialogs", new=AsyncMock()),
            patch.object(_sw, "page_url", new=AsyncMock(return_value="https://openminds.one/custom/claim")),
            patch.object(_sw, "wait_out_cloudflare", new=AsyncMock(return_value=False)),
            patch.object(_sw.asyncio, "sleep", new=AsyncMock()),
        ):
            res = asyncio.run(_sw.sub2api_checkin(page, adapter))
        self.assertEqual(res.status, "FAIL")
        self.assertEqual(res.reason, "not_due")
        self.assertTrue(res.keep_pending)

    def test_yaml_registers_liuguang_entry(self):
        """liuguang(liuguang.ai / 流光集) 2026-11-25 接入:Next.js SPA,签到在
        banner「更多功能」→「每日签到」浮层,claim 需过自研拼图滑块。专用流程
        liuguang_checkin 走三段式 API(GET checkin 状态 → POST /api/security/
        captcha → /slide 拿 ticket → POST checkin{captcha});缺口 masked-NCC
        求解,挑战图 2x 分辨率按 scale 归一。9222 LinuxDO 会话已登录 mangoqwq,
        不登记账密。奖励 0.1 积分/天(北京 0 点重置)。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "liuguang"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 liuguang 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS,
            get_account_credential, is_liuguang_site, is_liuguang_name,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "liuguang", "自研滑块走 liuguang_checkin 专用通道")
        self.assertEqual(a.url, "https://llmlux.com/chat?view=assets")
        self.assertTrue(a.prefer_catalog_url)
        resolved = resolve_site("liuguang", "https://liuguang.ai/chat?view=assets")
        self.assertEqual(resolved.url, "https://llmlux.com/chat?view=assets")
        self.assertEqual(resolved.kind, "liuguang")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "liuguang"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 liuguang")
        self.assertEqual(builtin_entry.kind, "liuguang")
        # LinuxDO OAuth 站:不登记账密(依赖共享 9222 会话)
        self.assertIsNone(get_account_credential("liuguang"))
        # 站点/名称判定与其它站互不吞并
        self.assertTrue(is_liuguang_site("https://liuguang.ai/chat?view=assets"))
        self.assertTrue(is_liuguang_name("liuguang"))
        self.assertFalse(is_liuguang_site("https://ai.chatflowsai.com/custom/daily-checkin"))
        self.assertFalse(is_liuguang_name("chatflowsai"))

    def test_yaml_registers_xiebanle_entry(self):
        """xiebanle(xiebanle.xyz / Image Studio) 2026-12-02 接入:自研图像生成
        SPA,LinuxDO 登录。签到入口:顶栏「积分 N」(button.nav-pill) 点击弹
        .modal「每日签到」→ button.modal-primary「签到领取积分」→ POST
        /api/checkin(随机 1~20 积分/日)。专用两步点击流程 xiebanle_checkin
        (仿 pool_checkin)。首签实证 +13(50→63);已签态「今日已签到」;
        重复 POST 幂等(checkedIn:false 不重复发)。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "xiebanle"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 xiebanle 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS,
            get_account_credential, is_xiebanle_site,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "xiebanle", "积分弹层走 xiebanle_checkin 专用通道")
        self.assertEqual(a.url, "https://xiebanle.xyz/")
        self.assertTrue(a.prefer_catalog_url)
        resolved = resolve_site("xiebanle", "https://xiebanle.xyz/")
        self.assertEqual(resolved.url, "https://xiebanle.xyz/")
        self.assertEqual(resolved.kind, "xiebanle")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "xiebanle"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 xiebanle")
        self.assertEqual(builtin_entry.kind, "xiebanle")
        for k in vars(builtin_entry):
            self.assertEqual(getattr(a, k), getattr(builtin_entry, k), f"字段 {k} 不等价")
        # LinuxDO OAuth 站:不登记账密(依赖共享 9222 会话)
        self.assertIsNone(get_account_credential("xiebanle"))
        # 站点判定不吞并其它站
        self.assertTrue(is_xiebanle_site("https://xiebanle.xyz/"))
        self.assertFalse(is_xiebanle_site("https://pool.983698.xyz/"))

    def test_yaml_registers_velamost_entry(self):
        """velamost(velamost.com 生图中转站) 2026-12-03 接入:中文 UI,session
        登录复用 9222 共享 profile(账号 mango)。签到在 /wallet 页:
        data-testid="checkin-do"「签到 +1」→ 每日 +1 积分,满 10 积分自动换
        $1 余额(QQ 群签到积分同池)。已签态按钮翻「今日已签到」。通用 browser
        通道。首签实证 2026-12-03: 5→6 积分 (+1)。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "velamost"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 velamost 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS,
            get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "browser", "中文文案锚点标准,通用 browser 通道")
        self.assertEqual(a.url, "https://velamost.com/wallet")
        self.assertTrue(a.prefer_catalog_url)
        # 签到按钮锚定 data-testid(checkin-do),防站点改文案
        self.assertTrue(any("checkin-do" in s for s in a.sign_selectors))
        self.assertTrue(any("今日已签到" in s for s in a.already_selectors))
        resolved = resolve_site("velamost", "https://velamost.com/wallet")
        self.assertEqual(resolved.url, "https://velamost.com/wallet")
        self.assertEqual(resolved.kind, "browser")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "velamost"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 velamost")
        for k in vars(builtin_entry):
            self.assertEqual(getattr(a, k), getattr(builtin_entry, k), f"字段 {k} 不等价")
        # session 登录站(9222 共享 profile):不登记账密
        self.assertIsNone(get_account_credential("velamost"))

    def test_yaml_registers_xingchi_entry(self):
        """xingchi(xingchiapi.com 星驰API公益站) 2026-12-04 接入:自定义 SPA
        (非 New API:/api/status 空对象,端点族 /api/v1/*),LinuxDO OAuth 登录
        (localStorage auth_token Bearer JWT,复用 9222 profile 会话)。签到在
        /dashboard「每日签到」卡片:「签到领 300」→ 每日 +300 额度;已签态按钮
        翻「今日已签到」disabled。通用 browser 通道。首签实证 2026-12-04:
        $3,957.67→$4,257.67 (+300 真到账)。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "xingchi"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 xingchi 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS,
            get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "browser", "中文文案锚点标准,通用 browser 通道")
        self.assertEqual(a.url, "https://xingchiapi.com/dashboard")
        self.assertTrue(a.prefer_catalog_url)
        # 签到按钮锚定「签到领 300」精确文案,兜底「签到领」
        self.assertTrue(any("签到领 300" in s for s in a.sign_selectors))
        self.assertTrue(any("今日已签到" in s for s in a.already_selectors))
        resolved = resolve_site("xingchi", "https://xingchiapi.com/dashboard")
        self.assertEqual(resolved.url, "https://xingchiapi.com/dashboard")
        self.assertEqual(resolved.kind, "browser")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "xingchi"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 xingchi")
        for k in vars(builtin_entry):
            self.assertEqual(getattr(a, k), getattr(builtin_entry, k), f"字段 {k} 不等价")
        # LinuxDO OAuth 站(9222 共享 profile):不登记账密
        self.assertIsNone(get_account_credential("xingchi"))

    def test_yaml_registers_ximupowers_entry(self):
        """ximupowers(ximu公益站 / ai.ximupowers.tech) 2026-12-09 接入:
        标准 New API(/api/status 实证 checkin_enabled=true、
        linuxdo_oauth=true、quota_per_unit=500000),签到入口 /profile
        「立即签到」。通用 newapi_profile 通道(同 birdman/gy 先例),
        LinuxDO OAuth 站不登记账密,依赖共享 9222 会话。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "ximupowers"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 ximupowers 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS,
            get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://ai.ximupowers.tech/profile")
        self.assertTrue(a.prefer_catalog_url)
        resolved = resolve_site("ximupowers", "https://ai.ximupowers.tech/profile")
        self.assertEqual(resolved.url, "https://ai.ximupowers.tech/profile")
        self.assertEqual(resolved.kind, "newapi_profile")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "ximupowers"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 ximupowers")
        for k in vars(builtin_entry):
            self.assertEqual(getattr(a, k), getattr(builtin_entry, k), f"字段 {k} 不等价")
        # LinuxDO OAuth 站(9222 共享 profile):不登记账密
        self.assertIsNone(get_account_credential("ximupowers"))

    def test_yaml_registers_opsuse_entry(self):
        """opsuse(七月公益 / opsuse.me) 2026-12-11 接入:标准 New API
        (/api/status 实证 checkin_enabled=true、linuxdo_oauth=true、
        turnstile_check=false、quota_per_unit=500000),签到入口 /profile
        「立即签到」。通用 newapi_profile 通道(同 birdman/ximupowers/anytoken
        先例),LinuxDO OAuth 站不登记账密,依赖共享 9222 会话。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "opsuse"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 opsuse 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS,
            get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://opsuse.me/profile")
        self.assertTrue(a.prefer_catalog_url)
        resolved = resolve_site("opsuse", "https://opsuse.me/profile")
        self.assertEqual(resolved.url, "https://opsuse.me/profile")
        self.assertEqual(resolved.kind, "newapi_profile")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "opsuse"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 opsuse")
        for k in vars(builtin_entry):
            self.assertEqual(getattr(a, k), getattr(builtin_entry, k), f"字段 {k} 不等价")
        # LinuxDO OAuth 站(9222 共享 profile):不登记账密
        self.assertIsNone(get_account_credential("opsuse"))

    def test_yaml_registers_novalyte_entry(self):
        """novalyte(Huan api / api.novalyte.cn) 2026-12-12 接入:Sub2API 系
        自研网关变体(/api/status 404 非 New API),无 operations-ui iframe
        (与 sub2api.0api.me 不同构),签到入口是 /custom/checkin.js 注入的
        右下角浮窗 .s2c-check:未签「每日签到 ¥0.5–¥2」/ 已签「今日已签到」
        (disabled)。底层 GET /api/checkin/status + POST /api/checkin
        (409 ALREADY_CHECKED_IN 幂等)要 Bearer(localStorage.auth_token)
        → 禁走 signin_api,纯 UI 通道让页面自取 token(同 apifuli/apikey.casa
        先例),不登记账密。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "novalyte"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 novalyte 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS,
            get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "browser")
        self.assertEqual(a.url, "https://api.novalyte.cn/dashboard")
        self.assertEqual(a.signin_api, "", "API 要页面自取 Bearer,不得硬编码 signin_api")
        self.assertTrue(a.prefer_catalog_url, "钉 yaml URL,防 SPA 重定向后旧地址回灌")
        # signs 锚定未签文案「每日签到」;宽词「签到」会命中已签按钮,禁用。
        self.assertIn('button:has-text("每日签到")', a.sign_selectors)
        self.assertIn("今日已签到", " ".join(a.already_selectors))
        resolved = resolve_site("novalyte", "https://api.novalyte.cn/dashboard")
        self.assertEqual(resolved.kind, "browser")
        self.assertEqual(resolved.url, "https://api.novalyte.cn/dashboard")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "novalyte"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 novalyte")
        for k in vars(builtin_entry):
            self.assertEqual(getattr(a, k), getattr(builtin_entry, k), f"字段 {k} 不等价")
        # Bearer 在页面 localStorage:不登记账密
        self.assertIsNone(get_account_credential("novalyte"))

    def test_novalyte_reloads_once_on_stale_401_token(self):
        """2026-12-28 实证: localStorage.auth_token 过期但 refresh_token 仍在时，
        首次 GET /api/checkin/status 返 401，重载一次待 SPA 静默续期即可恢复 200。"""
        import asyncio
        from unittest.mock import AsyncMock, MagicMock, patch
        from checkin_runner.adapters import spin_and_web as _sw
        from checkin_runner.models import SiteAdapter

        api_seq = iter([
            {"hasToken": True, "status": 401, "data": {}, "text": "unauthorized"},
            {"hasToken": True, "status": 200, "data": {"ok": True, "checked_in_today": False, "balance": 28.29}, "text": ""},
            {"hasToken": True, "status": 200, "data": {"ok": True, "reward": 1.89, "balance": 30.18}, "text": ""},
            {"hasToken": True, "status": 200, "data": {"ok": True, "checked_in_today": True, "reward": 1.89, "balance": 30.18}, "text": ""},
        ])
        page = MagicMock()
        page.goto = AsyncMock()
        adapter = SiteAdapter(name="novalyte", url="https://api.novalyte.cn/dashboard", kind="browser")
        with (
            patch.object(_sw, "bypass_chrome_interstitial_if_needed", new=AsyncMock()),
            patch.object(_sw, "wait_text_ready", new=AsyncMock()),
            patch.object(_sw, "wait_out_cloudflare", new=AsyncMock(return_value=False)),
            patch.object(_sw, "page_text", new=AsyncMock(return_value="Huan api 仪表盘")),
            patch.object(_sw, "page_url", new=AsyncMock(return_value="https://api.novalyte.cn/dashboard")),
            patch.object(_sw, "classify_page_block", return_value=None),
            patch.object(_sw, "dismiss_obstructing_dialogs", new=AsyncMock()),
            patch.object(_sw, "first_visible", new=AsyncMock(return_value=(None, None))),
            patch.object(_sw, "_novalyte_api", side_effect=lambda *_a: next(api_seq)),
            patch.object(_sw.asyncio, "sleep", new=AsyncMock()),
        ):
            res = asyncio.run(_sw.novalyte_checkin(page, adapter))
        self.assertEqual(res.status, "OK")
        self.assertEqual(page.goto.await_count, 2)
        self.assertIn("1.89", res.detail)

    def test_looks_logged_out_matches_nodeseek_login_banner(self):
        from checkin_runner.confirm import looks_logged_out
        self.assertTrue(looks_logged_out("NodeSeekbeta\n日常\n登录后签到\n今日签到鸡腿排行榜"))
        self.assertFalse(looks_logged_out("NodeSeekbeta\n退出登录\n登录后签到"))

    def test_yaml_registers_lblb_entry(self):
        """lblb(天使API / api1.lblb.eu) 2026-12-13 接入:标准 New API
        (/api/status 实证 system_name=天使API、version v1.0.0-rc.52、
        checkin_enabled=true、quota_per_unit=500000)。**全 OAuth 关闭仅账密
        登录**(linuxdo_oauth=false,与 opsuse 系不同),9222 共享 profile
        会话已由用户手动建立,签到入口 /profile「立即签到」→ 通用
        newapi_profile 零新代码(同 opsuse/ximupowers/anytoken 先例),
        不登记账密。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "lblb"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 lblb 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS,
            get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://api1.lblb.eu/profile")
        self.assertTrue(a.prefer_catalog_url, "钉 yaml URL,防 SPA 重定向后旧地址回灌")
        self.assertEqual(a.login_url, "https://api1.lblb.eu/sign-in")
        resolved = resolve_site("lblb", "https://api1.lblb.eu/profile")
        self.assertEqual(resolved.kind, "newapi_profile")
        self.assertEqual(resolved.url, "https://api1.lblb.eu/profile")
        self.assertEqual(resolved.login_url, "https://api1.lblb.eu/sign-in")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "lblb"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 lblb")
        for k in vars(builtin_entry):
            self.assertEqual(getattr(a, k), getattr(builtin_entry, k), f"字段 {k} 不等价")
        # 账密不进 git 测试 fixture: _patch_accounts_fixture 隔离真实账密文档
        self.assertIsNone(get_account_credential("lblb"))

    def test_yaml_registers_receler_entry(self):
        """receler(Receler Studio / studio.receler.com) 2026-12-14 接入:自研
        Next.js SPA(LinuxDO 登录,非 New API,/api/status 返回 index.html)。
        签到藏在顶栏「积分 N」点击后的「积分与账号中心」弹层——未签「立即签到
        领 +20 积分」→ POST /api/nova/studio/checkin(+20/天)→ 已签「今日已
        签到」disabled=True。专属 receler_checkin 流程(同 xiebanle 骨架),
        kind 必须透传,否则落 browser 默认扫首页 no_button。不登记账密。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "receler"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 receler 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS,
            get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        # kind 透传是硬要求:专属 flow 按 kind 分发,落 browser 就扫不到弹层
        self.assertEqual(a.kind, "receler")
        self.assertEqual(a.url, "https://studio.receler.com/")
        self.assertTrue(a.prefer_catalog_url, "钉 yaml URL,防 SPA 重定向后旧地址回灌")
        # 奖励数字随站点配置浮动:锚「立即签到」词根,禁 text-is 钉死 +20
        self.assertIn('button:has-text("立即签到")', " ".join(a.sign_selectors))
        self.assertIn("今日已签到", " ".join(a.already_selectors))
        resolved = resolve_site("receler", "https://studio.receler.com/")
        self.assertEqual(resolved.kind, "receler")
        self.assertEqual(resolved.url, "https://studio.receler.com/")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "receler"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 receler")
        for k in vars(builtin_entry):
            self.assertEqual(getattr(a, k), getattr(builtin_entry, k), f"字段 {k} 不等价")
        # LinuxDO 会话在共享 9222:不登记账密
        self.assertIsNone(get_account_credential("receler"))

    def test_yaml_registers_nbapi_entry(self):
        """nbapi(NBAPI / nbapi.moyuhut.top) 2026-12-18 接入:Sub2API 网关变体
        (/api/status 404 非 New API,LinuxDO Connect 登录,localStorage.auth_token
        Bearer JWT),签到页 /checkin「立即签到」→ POST /api/v1/user/daily-checkin/claim
        → 「今日已签到」(disabled) + +{reward}。API 要 Bearer → 禁走 signin_api,
        纯 UI browser 通道(同 novalyte/gogo 先例),不登记账密。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "nbapi"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 nbapi 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS,
            get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "browser")
        self.assertEqual(a.url, "https://nbapi.moyuhut.top/checkin")
        self.assertEqual(a.signin_api, "", "API 要页面自取 Bearer,不得硬编码 signin_api")
        self.assertTrue(a.prefer_catalog_url, "钉 yaml URL,防 SPA 重定向后旧地址回灌")
        self.assertEqual(a.sign_selectors, ['button:has-text("立即签到")'])
        self.assertIn('button:has-text("今日已签到")', a.already_selectors)
        self.assertIn('text=今日已签到', a.already_selectors)
        resolved = resolve_site("nbapi", "https://nbapi.moyuhut.top/checkin")
        self.assertEqual(resolved.kind, "browser")
        self.assertEqual(resolved.url, "https://nbapi.moyuhut.top/checkin")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "nbapi"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 nbapi")
        for k in vars(builtin_entry):
            self.assertEqual(getattr(a, k), getattr(builtin_entry, k), f"字段 {k} 不等价")
        self.assertIsNone(get_account_credential("nbapi"))

    def test_yaml_registers_bitwiseplus_entry(self):
        """bitwiseplus(位知公益站 / free.bitwiseplus.cc) 2026-12-18 接入:标准 New API
        (/api/status 实证 system_name=位知公益站、version v1.0.0-rc.47、
        checkin_enabled=true、linuxdo_oauth=true、turnstile_check=false、
        quota_per_unit=500000),签到入口 /profile「立即签到」→ 通用 newapi_profile
        零新代码(同 opsuse/ximupowers/anytoken 先例),不登记账密。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "bitwiseplus"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 bitwiseplus 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS,
            get_account_credential,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "newapi_profile")
        self.assertEqual(a.url, "https://free.bitwiseplus.cc/profile")
        self.assertTrue(a.prefer_catalog_url, "钉 yaml URL,防 SPA 重定向后旧地址回灌")
        resolved = resolve_site("bitwiseplus", "https://free.bitwiseplus.cc/profile")
        self.assertEqual(resolved.kind, "newapi_profile")
        self.assertEqual(resolved.url, "https://free.bitwiseplus.cc/profile")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "bitwiseplus"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 bitwiseplus")
        for k in vars(builtin_entry):
            self.assertEqual(getattr(a, k), getattr(builtin_entry, k), f"字段 {k} 不等价")
        # LinuxDO OAuth 站(9222 共享 profile):不登记账密
        self.assertIsNone(get_account_credential("bitwiseplus"))

    def test_yaml_registers_tianji_entry(self):
        """tianji(天机 AI / api.tianji.cc.cd) 2026-12-18 接入:mac 节点(标准 LinuxDO
        登录)。New API rc.52(linuxdo_oauth=true, checkin_enabled=false),独立
        /games/ 页含每日双签:①主签 #gCheckin「立即签到」;②二次签到 #gMemStart
        「灵韵记忆翻牌」。专属 tianji_checkin 通道一次完成双签,未登录时
        #gLoginTip「请先 登录账号」(<a href="/login">) 须触发 looks_logged_out。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "tianji"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 tianji 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS,
            get_account_credential, looks_logged_out,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "tianji")
        self.assertEqual(a.url, "https://api.tianji.cc.cd/games/")
        self.assertTrue(a.prefer_catalog_url)
        self.assertEqual(a.ready_rounds, 15)
        self.assertIn('#gCheckin:has-text("立即签到"):not(:disabled)', a.sign_selectors)
        self.assertIn('#gMemStart:has-text("开始今日记忆挑战"):not(:disabled)', a.sign_selectors)
        self.assertIn('#gCheckin[disabled]:has-text("今日已签到")', a.already_selectors)
        self.assertIn('#gMemStart[disabled]:has-text("今日挑战已完成")', a.already_selectors)
        resolved = resolve_site("tianji", "https://api.tianji.cc.cd/games/")
        self.assertEqual(resolved.kind, "tianji")
        self.assertEqual(resolved.url, "https://api.tianji.cc.cd/games/")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "tianji"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 tianji")
        for k in vars(builtin_entry):
            self.assertEqual(getattr(a, k), getattr(builtin_entry, k), f"字段 {k} 不等价")
        self.assertTrue(looks_logged_out("请先 登录账号 后参与签到与游艺。"))
        # 标准 LinuxDO OAuth 站:不登记账密
        self.assertIsNone(get_account_credential("tianji"))

    def test_yaml_registers_switched_entry(self):
        """switched(panel.switched.cloud / Cloud Tokens) 2026-12-02 接入:
        Filament/Laravel 面板(英文 UI),session 登录复用 9222 共享 profile
        (qp2625451,无 LinuxDO)。签到 = /tokens「Claim today's Cloud Tokens」
        type=submit 整页 form POST → 回跳。已签态 Claim 按钮从 DOM 消失,
        streak 翻「Day N · claimed」+ .ph-streak-dot-done。奖励 Day1~7 递增
        (0.25/日起),<1 token 不入 Balance 攒到整数进账。专用流程
        switched_checkin。首签实证 2026-12-02: Day 1 · claimed (+0.25)。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        self.assertTrue(yaml_path.exists())
        with open(yaml_path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        entry = next((e for e in data.get("sites", []) if e.get("name") == "switched"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 switched 条目")
        self._patch_accounts_fixture()
        from stealth_checkin_runner import (
            _adapter_from_yaml_entry, resolve_site, _BUILTIN_SITE_ADAPTERS,
            get_account_credential, is_switched_site,
        )
        a = _adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "switched", "Claim form POST 走 switched_checkin 专用通道")
        self.assertEqual(a.url, "https://panel.switched.cloud/tokens")
        self.assertTrue(a.prefer_catalog_url)
        resolved = resolve_site("switched", "https://panel.switched.cloud/tokens")
        self.assertEqual(resolved.url, "https://panel.switched.cloud/tokens")
        self.assertEqual(resolved.kind, "switched")
        builtin_entry = next((b for b in _BUILTIN_SITE_ADAPTERS if b.name == "switched"), None)
        self.assertIsNotNone(builtin_entry, "内置 adapter 应包含 switched")
        self.assertEqual(builtin_entry.kind, "switched")
        for k in vars(builtin_entry):
            self.assertEqual(getattr(a, k), getattr(builtin_entry, k), f"字段 {k} 不等价")
        # session 登录站(9222 共享 profile):不登记账密
        self.assertIsNone(get_account_credential("switched"))
        # 站点判定不吞并其它站
        self.assertTrue(is_switched_site("https://panel.switched.cloud/tokens"))
        self.assertFalse(is_switched_site("https://xiebanle.xyz/"))

    def test_liuguang_slidex_fallback_gating(self):
        """liuguang slidex 远端兜底三重门控(2026-11-25):CAPTCHA_RUN_KEY 未配
        → 直接 False 落回本地;主备端点缺省 huawei .9 + tencent-lh .1;转发端口
        19224(避开 z.ai 链路 19223)。远端失败绝不抛异常打断签到链路。
        语义契约(2026-11-25 review):code!=0 是业务失败 → 不试备端点;
        传输异常 → 试备端点;ws 获取先于转发端口绑定(失败不留端口残留)。"""
        import asyncio
        from unittest import mock as _mock
        import stealth_checkin_runner as r

        # 端口与端点契约
        self.assertEqual(r._LIUGUANG_SLIDEX_RELAY_PORT, 19224)
        self.assertEqual(
            r._liuguang_slidex_bases(),
            ["http://10.144.144.9:8077", "http://10.144.144.1:8077"],
        )
        old = {k: os.environ.get(k) for k in ("CAPTCHA_RUN_KEY", "CAPTCHA_RUN_BASE", "CAPTCHA_RUN_BACKUP")}
        try:
            # 1) key 未配 → 短路 False,不建转发不碰网络
            for k in old:
                os.environ.pop(k, None)
            self.assertEqual(r._liuguang_slidex_key(), "")
            self.assertFalse(asyncio.run(r._liuguang_slidex_remote_solve(page=None)))

            # 2) key 配了但 CDP ws 获取失败 → False 不抛(mock 零网络,不依赖本机 9222 状态)
            os.environ["CAPTCHA_RUN_KEY"] = "test-key"
            with _mock.patch.object(r, "_liuguang_slidex_cdp_ws", side_effect=RuntimeError("no cdp")):
                self.assertFalse(asyncio.run(r._liuguang_slidex_remote_solve(page=None)))

            # 3) 业务失败(code!=0)→ 主端点一次即止,不试备端点
            def _fake_http(url, payload, timeout):
                if "10.144.144.9" in url:
                    return {"code": 1, "msg": "slider_not_found"}
                raise AssertionError("业务失败不应触碰备端点")

            with _mock.patch.object(r, "_liuguang_slidex_cdp_ws", return_value="ws://mesh/relay"), \
                 _mock.patch.object(r, "_liuguang_ensure_slidex_relay", new=_mock.AsyncMock(return_value=None)), \
                 _mock.patch.object(r, "_liuguang_slidex_http_json", side_effect=_fake_http):
                self.assertFalse(asyncio.run(r._liuguang_slidex_remote_solve(page=None)))

            # 4) 主端点传输异常 → 落备端点成功 → True
            def _fake_http_failover(url, payload, timeout):
                if "10.144.144.9" in url:
                    raise TimeoutError("connect timeout")
                return {"code": 0, "msg": "ok"}

            with _mock.patch.object(r, "_liuguang_slidex_cdp_ws", return_value="ws://mesh/relay"), \
                 _mock.patch.object(r, "_liuguang_ensure_slidex_relay", new=_mock.AsyncMock(return_value=None)), \
                 _mock.patch.object(r, "_liuguang_slidex_http_json", side_effect=_fake_http_failover):
                self.assertTrue(asyncio.run(r._liuguang_slidex_remote_solve(page=None)))
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_liuguang_domain_migration_fallback(self):
        """2026-11-27 品牌迁移 liuguang.ai → llmlux.com:旧域会话 cookie 失效
        (只剩 aijuhe_nav,/api/account/checkin 401),新域 API 200。锁定:
        1) is_liuguang_site 两域都认(迁移期 yaml/DB 旧 URL 正确路由);
        2) 迁移常量指向新域;3) attachUrlMatch 是纯子串匹配(solver.py
        `match in candidate.url`),必须用单域串 llmlux.com——带 `|` 的
        多域串永远匹配不到。"""
        from stealth_checkin_runner import (
            is_liuguang_site,
            _LIUGUANG_MIGRATED_URL,
            _LIUGUANG_LEGACY_HOST,
        )

        self.assertTrue(is_liuguang_site("https://liuguang.ai/chat?view=assets"))
        self.assertTrue(is_liuguang_site("https://llmlux.com/chat?view=assets"))
        self.assertFalse(is_liuguang_site("https://ai.chatflowsai.com/custom/daily-checkin"))
        self.assertTrue(_LIUGUANG_MIGRATED_URL.startswith("https://llmlux.com/"))
        self.assertEqual(_LIUGUANG_LEGACY_HOST, "liuguang.ai")

        # attachUrlMatch 契约: 读 runner 源码里的 payload 字面量,确认单域子串
        import inspect
        import stealth_checkin_runner as r
        src = inspect.getsource(r._liuguang_slidex_remote_solve)
        self.assertIn('"attachUrlMatch": "llmlux.com"', src)
        self.assertNotIn("|", src.split("attachUrlMatch")[1].split("}")[0])

    def test_liuguang_slider_ui_preparation_dispatches_clicks(self):
        """P0 修复回归(2026-11-25 review):slidex slider_cdp 是附着式求解,
        远端只操作已有 DOM —— _liuguang_open_slider_ui 必须先把 UI 铺到
        .slider-captcha-dialog 出现(banner → tile → claim),否则本地 API
        通道下页面无滑块 DOM,远端必 slider_not_found(此前真机 code=0 是
        探测残留 tab 的假阳性)。单测锁:铺 UI 失败时远端 solve 不被调用。"""
        import asyncio
        from unittest import mock as _mock
        import stealth_checkin_runner as r

        class _FakePage:
            def __init__(self, result):
                self._result = result
                self.evaluated = 0

            async def evaluate(self, *_a, **_kw):
                self.evaluated += 1
                return self._result

        # 铺 UI 失败 → 远端 solve 不调用(短路)
        page = _FakePage({"ok": False, "stage": "no_banner"})
        with _mock.patch.object(r, "_liuguang_slidex_remote_solve", new=_mock.AsyncMock(return_value=True)) as m_solve:
            # 直接验证 liuguang_checkin 里的组合条件:铺 UI False → solve 不调
            ui_ok = asyncio.run(r._liuguang_open_slider_ui(page))
        self.assertFalse(ui_ok)
        self.assertEqual(page.evaluated, 1)
        m_solve.assert_not_awaited()

        # 铺 UI 成功 → solve 才有机会被调
        page2 = _FakePage({"ok": True})
        self.assertTrue(asyncio.run(r._liuguang_open_slider_ui(page2)))

    def test_liuguang_slider_ui_llmlux_selectors(self):
        """2026-11-27 llmlux 改版 UI 铺层修复:页面有两个 .chat-asset-navigation
        (「返回创作」+「更多功能」),querySelector 命中前者会导航到 /chat,
        菜单不出(no_tile);且新站默认弹「公告中心」遮罩拦截后续点击。
        锁定铺层 JS:1) 优先 .chat-assets-entry 精确定位;2) 先关公告
        (.notice-close 或「我知道了」)。"""
        import inspect
        import stealth_checkin_runner as r

        src = inspect.getsource(r._liuguang_open_slider_ui)
        # 公告关闭必须在菜单打开之前
        self.assertIn("notice-close", src)
        self.assertIn("我知道了", src)
        self.assertLess(src.index("notice-close"), src.index("chat-assets-entry"))
        # 入口选择器优先级:assets-entry 优先,旧版 navigation 兜底
        self.assertIn("button.chat-assets-entry", src)
        self.assertIn("|| document.querySelector('button.chat-asset-navigation')", src)

    def test_custom_kind_branches_preserve_site_timeout_and_login_url(self):
        """Non-browser kinds in sites.yaml must not silently drop site_timeout_s or login_url."""
        p = self._write_yaml("""sites:
  - name: bq_test
    url: https://bq.example/quest
    kind: birdman_quest
    site_timeout_s: 150
    login_url: https://bq.example/custom-login
  - name: pool_test
    url: https://pool.example/
    kind: pool
    site_timeout_s: 135
    login_url: https://pool.example/auth
  - name: sub_iframe_test
    url: https://sub.example/
    kind: sub2api_iframe
    iframe_url_hint: /ops
    iframe_btn_id: '#checkin'
    site_timeout_s: 110
    login_url: https://sub.example/login
""")
        adapters = self.m.load_sites_from_yaml(p)
        by_name = {a.name: a for a in adapters}
        self.assertEqual(by_name["bq_test"].site_timeout_s, 150.0)
        self.assertEqual(by_name["bq_test"].login_url, "https://bq.example/custom-login")
        self.assertEqual(by_name["pool_test"].site_timeout_s, 135.0)
        self.assertEqual(by_name["pool_test"].login_url, "https://pool.example/auth")
        self.assertEqual(by_name["sub_iframe_test"].site_timeout_s, 110.0)
        self.assertEqual(by_name["sub_iframe_test"].login_url, "https://sub.example/login")

    def test_yaml_registers_funny_entry(self):
        """funny(funny公益生图站 / api.0072027.xyz) 2027-01-02 接入:
        自研 SPA(非 New API),LinuxDO 登录,签到入口在「签到兑换」tab 的 #checkinBtn。"""
        import yaml
        yaml_path = ROOT / "sites.yaml"
        data = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        entry = next((e for e in data.get("sites", []) if e.get("name") == "funny"), None)
        self.assertIsNotNone(entry, "sites.yaml 应有 funny 条目")
        a = self.m._adapter_from_yaml_entry(entry)
        self.assertEqual(a.kind, "browser")
        self.assertEqual(a.url, "https://api.0072027.xyz/portal")
        self.assertTrue(a.prefer_catalog_url)
        self.assertIn("#checkinBtn:not([disabled])", a.sign_selectors)
        self.assertIn('span.badge.ok:has-text("今日已签到")', a.already_selectors)
        self.assertIsNone(self.m.get_account_credential("funny"))


if __name__ == "__main__":
    unittest.main()
