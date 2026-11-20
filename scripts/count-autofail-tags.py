#!/usr/bin/env python3
"""Count today's retry-able auto-fail rows without touching CDP or business DB.

Exit codes: 0 = rows found (count printed), 5 = zero rows (caller must NOT
flip the batch exit code green on a retry pass).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(os.environ.get("DAILY_CHECKIN_ROOT", Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(ROOT))

from stealth_checkin_runner import parse_auto_fail_tasks  # noqa: E402


def task_file_path() -> Path:
    env_dir = (os.environ.get("DAILY_CHECKIN_TASKS_DIR") or "").strip()
    day = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    if day:
        return day
    from datetime import date
    name = f"{date.today():%Y-%m-%d} 每日任务.md"
    if env_dir:
        return Path(env_dir) / name
    from checkin_core.store import obsidian_daily_task_path
    return Path(obsidian_daily_task_path(f"{date.today():%Y-%m-%d}"))


content = task_file_path().read_text(encoding="utf-8") if task_file_path().exists() else ""
rows = parse_auto_fail_tasks(content)
print(len(rows))
sys.exit(0 if rows else 5)
