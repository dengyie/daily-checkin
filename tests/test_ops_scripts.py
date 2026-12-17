"""Ops-script source-contract tests (morning-batch / sync / dispatch launchers).

These scripts carry the morning-batch 08:10 high-availability chain:
launch-daily-batch.sh -> daily-checkin-cron.py -> sync-db-to-panel-mac.sh, and the
Windows twin run-checkin-win.ps1 -> sync-db-to-panel.ps1. A regression that
silently drops the post-batch sync or breaks the atomic-rename protocol shows
up here as a failed contract instead of a stale panel replica.

Style: text-contract assertions on the script source (same pattern as
TestDispatchCli.test_launch_agent_script_..., no execution, no network).
"""
import os
import unittest
from pathlib import Path

import pytest

pytestmark = [pytest.mark.ops]

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"


def _read(name: str) -> str:
    path = SCRIPTS / name
    assert path.exists(), f"ops script missing: {path}"
    return path.read_text(encoding="utf-8")


class SyncDbToPxedContractTests(unittest.TestCase):
    """Mac -> panel atomic sync (scp to .incoming + remote mv)."""

    def test_atomic_replace_protocol(self):
        text = _read("sync-db-to-panel-mac.sh")
        self.assertIn("wal_checkpoint(TRUNCATE)", text)
        self.assertIn(".system.db.incoming", text)
        # rename happens on the remote host after scp succeeds
        self.assertIn("mv", text)

    def test_default_targets_tencent_vps(self):
        """2026-11-26 pxed 报废迁移:默认别名/路径必须钉在面板宿主新址,
        防止回退到已下线的 pxed-direct(该串不得再出现在活跃赋值中)。"""
        text = _read("sync-db-to-panel-mac.sh")
        self.assertIn("tencent-vps", text)
        self.assertIn("/opt/daily-checkin/data/system.db", text)
        self.assertNotIn("pxed-direct =", text)

    def test_missing_db_env_skips(self):
        text = _read("sync-db-to-panel-mac.sh")
        self.assertIn("DAILY_CHECKIN_DB", text)
        self.assertIn("skip", text)

    def test_no_zsh_only_parameter_expansions(self):
        """The shebang only governs direct execution; the script must also
        survive `bash script.sh` / `sh script.sh` invocations (an operator
        sourcing env.sh in bash hit "h: unbound variable" on 2026-11-13 via
        `${REMOTE_PATH:h}`). Ban zsh modifiers and keep the POSIX dirname."""
        text = _read("sync-db-to-panel-mac.sh")
        for bad in (":h}", ":t}", ":r}", ":e}"):
            self.assertNotIn(bad, text)
        self.assertIn('dirname "$REMOTE_PATH"', text)


class SyncDbToPanelContractTests(unittest.TestCase):
    """Windows -> panel atomic sync (twin of sync-db-to-panel-mac.sh)."""

    def test_atomic_replace_protocol(self):
        text = _read("sync-db-to-panel.ps1")
        self.assertIn("wal_checkpoint(TRUNCATE)", text)
        self.assertIn(".system.db.incoming", text)
        self.assertIn("mv ${RemoteTmp} ${RemotePath}", text)

    def test_env_defaults_and_skip_guard(self):
        text = _read("sync-db-to-panel.ps1")
        self.assertIn("tencent-lh", text)
        self.assertIn("/opt/daily-checkin/data/system-win.db", text)
        self.assertIn("DAILY_CHECKIN_DB not set or missing, skip", text)


class LaunchDailyBatchContractTests(unittest.TestCase):
    """launchd 08:10 entry: staging env -> cron batch -> post-batch sync."""

    def test_sources_staging_env_and_venv_python(self):
        text = _read("launch-daily-batch.sh")
        self.assertIn("daily-checkin-staging/env.sh", text)
        self.assertIn("daily-checkin-cron.py", text)
        self.assertIn("--source cron", text)
        self.assertIn(".venv/bin/python", text)

    def test_runs_post_batch_panel_sync(self):
        text = _read("launch-daily-batch.sh")
        self.assertIn("sync-db-to-panel-mac.sh", text)
        self.assertIn("exit $EXIT_CODE", text)


class RunCheckinWinContractTests(unittest.TestCase):
    """Windows morning batch: runner invocation + post-batch replica sync."""

    def test_invokes_runner_with_cdp_9222(self):
        text = _read("run-checkin-win.ps1")
        self.assertIn("stealth_checkin_runner.py", text)
        self.assertIn('"--cdp", "9222"', text)

    def test_cdp_connect_timeout_widened_for_cold_start(self):
        """2026-11-27: 晨批 CDP 冷连接瞬态导致 run81 exit=2,
        ps1 放宽 CONNECT_TIMEOUT_S/RETRIES 抗冷连(实测冷 15s/热 0.5s)。"""
        text = _read("run-checkin-win.ps1")
        self.assertIn("CONNECT_TIMEOUT_S", text)
        self.assertIn("45.0", text)
        self.assertIn("CONNECT_RETRIES", text)
        self.assertIn('"4"', text)

    def test_post_batch_sync_targets_win_replica(self):
        text = _read("run-checkin-win.ps1")
        self.assertIn("DAILY_CHECKIN_SYNC_REMOTE_PATH", text)
        self.assertIn("/opt/daily-checkin/data/system-win.db", text)
        self.assertIn("sync-db-to-panel.ps1", text)
        # alias 必须显式钉到面板宿主:2026-11-26 pxed 报废后旧别名静默超时
        self.assertIn('DAILY_CHECKIN_SYNC_SSH_ALIAS = "tencent-lh"', text)


class WinLauncherContractTests(unittest.TestCase):
    """Windows entry scripts staying non-empty and wired to the ps1 layer."""

    def test_batch_scripts_wired(self):
        run_bat = _read("run-checkin-win.bat")
        self.assertIn("stealth_checkin_runner.py", run_bat)
        self.assertIn("--cdp 9222", run_bat)
        self.assertIn("DAILY_CHECKIN_DB=", run_bat)
        start_bat = _read("start-all-win.bat")
        self.assertIn("start-all-win.ps1", start_bat)

    def test_dispatch_agent_launcher_nonempty_and_env_wired(self):
        text = _read("launch-dispatch-agent-win.ps1")
        self.assertIn("DAILY_CHECKIN_DISPATCH_TOKEN", text)
        self.assertIn("GetEnvironmentVariable", text)  # never hardcodes the token
        # keeps the executor-node DB independent from the Mac node
        self.assertIn("E:\\project\\daily-checkin\\data\\system.db", text)

    def test_dispatch_agent_launcher_sync_targets_panel_replica(self):
        """2026-11-28 P1-1: launcher 是 resident agent 的顶层 env,压过
        sync-db-to-panel.ps1 的默认值;漏迁 pxed-direct 会让 agent 回调后的
        _sync_db 全部打到已报废主机,晨批外 win 副本永久 stale。"""
        text = _read("launch-dispatch-agent-win.ps1")
        self.assertIn('DAILY_CHECKIN_SYNC_SSH_ALIAS = "tencent-lh"', text)
        self.assertNotIn("pxed-direct", text)
        self.assertIn('DAILY_CHECKIN_SYNC_REMOTE_PATH = "/opt/daily-checkin/data/system-win.db"', text)
        self.assertNotIn("/data/daily-checkin/data/system-win.db", text)

    def test_dispatch_agent_launcher_cdp_cold_connect_widened(self):
        """2026-11-28 P2-1: agent 派发的 runner 子进程继承本 env,冷连参数
        必须与晨批(run-checkin-win.ps1)一致,否则面板直推作业复现 run81 exit=2。"""
        text = _read("launch-dispatch-agent-win.ps1")
        self.assertIn('$env:CONNECT_TIMEOUT_S = "45.0"', text)
        self.assertIn('$env:CONNECT_RETRIES = "4"', text)

    def test_hidden_vbs_launcher_targets_agent_ps1(self):
        text = _read("start-dispatch-agent-win-hidden.vbs")
        self.assertIn("launch-dispatch-agent-win.ps1", text)
        self.assertIn("WScript.Quit", text)

    def test_windows_launchers_and_doctor_share_log_dir(self):
        """Windows batch runner, dispatch agent, and doctor must use the exact
        same DAILY_CHECKIN_LOG_DIR so runner_lock_probe() and acquire_run_lock()
        share the same daily-checkin.lock file (no split lock files)."""
        expected_log_dir = '$env:DAILY_CHECKIN_LOG_DIR = "E:\\project\\daily-checkin\\data\\logs"'
        self.assertIn(expected_log_dir, _read("run-checkin-win.ps1"))
        self.assertIn(expected_log_dir, _read("launch-dispatch-agent-win.ps1"))
        doctor_ps1 = _read("doctor-win.ps1")
        self.assertIn(expected_log_dir, doctor_ps1)
        self.assertIn("conda\\python.exe", doctor_ps1)

    def test_sync_db_to_panel_ps1_hydrates_callback_tunnel_vars(self):
        text = _read("sync-db-to-panel.ps1")
        self.assertIn("DAILY_CHECKIN_DISPATCH_CALLBACK_URL", text)
        self.assertIn("DAILY_CHECKIN_CALLBACK_TUNNEL_LOCAL_PORT", text)

    def test_env_example_cf_solver_bases_not_duplicated(self):
        env_ex = (ROOT / "config" / "env.example").read_text(encoding="utf-8")
        self.assertIn("10.144.144.9:8077,http://10.144.144.1:8077", env_ex)
        self.assertNotIn("10.144.144.9:8077,http://10.144.144.9:8077", env_ex)


if __name__ == "__main__":
    unittest.main()
