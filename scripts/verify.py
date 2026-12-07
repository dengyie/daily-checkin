#!/usr/bin/env python3
"""Unified local & CI verification gate for daily-checkin.

Modes:
  --fast   Pre-commit gate: recursive py_compile, git diff --check, frontend
           typecheck + Vitest + Vite build + web/ drift check, and fast pytest.
  --full   Pre-push / release gate: everything in --fast plus runner tests,
           Playwright real-browser CSP E2E, and OS script syntax checks.
"""
from __future__ import annotations

import argparse
import importlib.util
import os
import py_compile
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _step(title: str) -> None:
    print(f"\n==> {title}", flush=True)


def _run(cmd: list[str], cwd: Path = ROOT, extra_env: dict[str, str] | None = None) -> None:
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    print("+", " ".join(cmd), f"(cwd={cwd})", flush=True)
    res = subprocess.run(cmd, cwd=cwd, env=env)
    if res.returncode != 0:
        raise SystemExit(res.returncode)


def _compile_all_python() -> int:
    _step("Recursive py_compile across repo Python sources")
    py_files = [
        p
        for p in [
            ROOT / "stealth_checkin_runner.py",
            ROOT / "cdp_launch.py",
            *sorted((ROOT / "checkin_core").rglob("*.py")),
            *sorted((ROOT / "checkin_runner").rglob("*.py")),
            *sorted((ROOT / "scripts").rglob("*.py")),
            *sorted((ROOT / "tests").rglob("*.py")),
        ]
        if p.is_file() and "__pycache__" not in p.parts
    ]
    for path in py_files:
        py_compile.compile(str(path), doraise=True)
    print(f"Compiled {len(py_files)} Python files cleanly.")
    return len(py_files)


def _npm_cmd() -> str:
    return "npm.cmd" if sys.platform.startswith("win") else "npm"


def _run_frontend(check_drift: bool) -> None:
    _step("Frontend typecheck, Vitest suite, Vite build & bundle syntax check")
    fe = ROOT / "frontend"
    npm = _npm_cmd()
    _run([npm, "run", "typecheck"], cwd=fe)
    _run([npm, "test"], cwd=fe)
    _run([npm, "run", "build"], cwd=fe)

    # Ensure LF line endings on compiled web/ assets on Windows so git diff
    # matches Linux CI (.gitattributes: web/* text eol=lf) identically.
    for name in ("index.html", "app.js", "style.css"):
        target = ROOT / "web" / name
        if target.is_file():
            raw = target.read_bytes()
            norm = raw.replace(b"\r\n", b"\n")
            if norm != raw:
                target.write_bytes(norm)

    node = shutil.which("node")
    if not node:
        raise SystemExit("node executable not found on PATH")
    _run([node, "--check", "web/app.js"], cwd=ROOT)

    if check_drift:
        _step("Check web/ bundle freshness (git diff --exit-code -- web/)")
        _run(["git", "diff", "--exit-code", "--", "web/"], cwd=ROOT)


def _pytest_extra_flags() -> list[str]:
    flags: list[str] = []
    if importlib.util.find_spec("xdist"):
        flags.extend(["-n", "auto"])
    if importlib.util.find_spec("pytest_timeout"):
        flags.extend(["--timeout=120", "--timeout-method=thread"])
    return flags


def _run_pytest(marker_expr: str) -> None:
    _step(f"Run pytest ({marker_expr or 'all tests'})")
    cmd = [sys.executable, "-m", "pytest", "tests/", "-q", *_pytest_extra_flags()]
    if marker_expr:
        cmd.extend(["-m", marker_expr])
    _run(cmd, cwd=ROOT, extra_env={"PYTHONUTF8": "1"})


def _check_shell_and_ps1() -> None:
    if sys.platform.startswith("win"):
        _step("Validate PowerShell scripts AST syntax")
        ps_files = sorted((ROOT / "scripts").glob("*.ps1"))
        cmd = [
            "powershell",
            "-NoProfile",
            "-Command",
            (
                "$errs = 0; "
                "Get-ChildItem 'scripts\\*.ps1' | ForEach-Object { "
                "$e=$null; $t=$null; "
                "[System.Management.Automation.Language.Parser]::ParseFile($_.FullName, [ref]$t, [ref]$e) | Out-Null; "
                "if ($e.Count -gt 0) { Write-Error ($_.Name + ': ' + ($e | Out-String)); $errs++ } "
                "}; if ($errs -gt 0) { exit 1 }"
            ),
        ]
        _run(cmd, cwd=ROOT)
        print(f"Validated {len(ps_files)} .ps1 scripts.")
    else:
        bash = shutil.which("bash")
        if bash:
            _step("Validate shell scripts (bash -n)")
            for sh_file in sorted((ROOT / "scripts").glob("*.sh")):
                _run([bash, "-n", str(sh_file)], cwd=ROOT)


def main() -> None:
    parser = argparse.ArgumentParser(description="Unified daily-checkin verification runner")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--fast", action="store_true", help="Fast pre-commit gate (default)")
    group.add_argument("--full", action="store_true", help="Full release gate incl. runner & browser CSP E2E")
    parser.add_argument("--no-drift-check", action="store_true", help="Skip git diff check on web/")
    args = parser.parse_args()

    _compile_all_python()
    _run_frontend(check_drift=not args.no_drift_check)

    _step("Check git whitespace/conflict markers (git diff --check)")
    _run(["git", "diff", "--check"], cwd=ROOT)

    if args.full:
        _check_shell_and_ps1()
        _run_pytest("")
    else:
        _run_pytest("not runner and not e2e")

    print("\nALL VERIFICATION GATES PASSED.", flush=True)


if __name__ == "__main__":
    main()
