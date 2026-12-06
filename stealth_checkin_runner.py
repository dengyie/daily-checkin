#!/usr/bin/env python3
"""Backwards-compatible thin facade for the modular `checkin_runner` package.

All core runner logic lives under `checkin_runner/` (strict layered DAG).
This entrypoint re-exports all runner symbols and syncs runtime attribute
assignments / test monkeypatches into active submodules via `_SyncedFacadeModule`.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

# Windows consoles may default to a legacy code page such as cp1252. The runner
# prints Chinese status messages, so make its own text streams UTF-8 before any
# fallback path can turn a recoverable Obsidian error into UnicodeEncodeError.
for _console_stream in (sys.stdout, sys.stderr):
    try:
        _console_stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError, ValueError):
        pass

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import cdp_launch  # noqa: E402,F401
from checkin_runner import _runtime  # noqa: E402

_runtime.reload_env()
_runtime.bind_all_exports(globals())
_runtime.register_facade(sys.modules[__name__])


if __name__ == "__main__":
    lock_handle = acquire_run_lock()  # noqa: F405
    if lock_handle is None:
        print("Another daily-checkin batch is already running", flush=True)
        raise SystemExit(4)
    try:
        raise SystemExit(asyncio.run(run(sys.argv[1:])))  # noqa: F405
    finally:
        release_run_lock(lock_handle)  # noqa: F405
