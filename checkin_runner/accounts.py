"""Auto-extracted Phase 1 module: checkin_runner.accounts."""
from __future__ import annotations

import sys
import re
from pathlib import Path

from checkin_runner.config import (
    ACCOUNTS_FILE,
)

# --- Account+password credential reading (纯账密站登录用) ---------------------
# Credential doc format (one block per site):
#     百倍（sub.100xlabs.space）
#     your_qq_email@example.com
#     your_id_number
# Lines starting with #/> are comments; （…） lines are inline notes that void the
# current group; ___ / --- are placeholders. Site-name lines look like "百倍（…）" —
# the part before the parenthesis is the runner site name. Secrets live only here
# (vault, iCloud, not in git) and in runtime memory — never in reason/detail/evidence/log.
_ACCOUNTS_CACHE: dict[str, tuple[str, str]] | None = None


def _materialize_icloud(path: Path) -> None:
    """Force-download an iCloud placeholder if the real file is absent but a
    `.icloud` stub exists. brctl only exists on macOS; on other hosts iCloud
    placeholders never occur, so this is a strict no-op. brctl blocks until the
    download completes; any error is swallowed so the caller's read_text can
    still trigger macOS auto-fetch."""
    if sys.platform != "darwin":
        return
    stub = path.parent / (path.name + ".icloud")
    if path.is_file() or not stub.is_file():
        return
    try:
        import subprocess
        # brctl blocks until the download finishes; the 120s timeout is a bounded
        # anti-hang backstop so a stalled iCloud cannot hold the batch. This runs
        # only once per uncached credential file at startup, and on timeout the
        # exception is swallowed — read_text below still triggers macOS auto-fetch.
        subprocess.run(["brctl", "download", str(path)], check=True, timeout=120)
    except Exception:
        pass


def read_accounts_file() -> str:
    """Read the credential doc as UTF-8 text. Materializes an iCloud placeholder first,
    and falls back/merges staging accounts.md if present so CLI/cron runs share creds."""
    content = ""
    if ACCOUNTS_FILE.is_file():
        try:
            _materialize_icloud(ACCOUNTS_FILE)
            content = ACCOUNTS_FILE.read_text(encoding="utf-8")
        except Exception:
            pass
    # Staging fallback / merge
    staging_file = Path.home() / "daily-checkin-staging" / "data" / "accounts.md"
    if staging_file.is_file() and staging_file.resolve() != ACCOUNTS_FILE.resolve():
        try:
            staging_content = staging_file.read_text(encoding="utf-8")
            content = f"{content}\n\n{staging_content}" if content else staging_content
        except Exception:
            pass
    if not content and ACCOUNTS_FILE.is_file():
        return ACCOUNTS_FILE.read_text(encoding="utf-8")
    return content


def parse_accounts_doc(content: str) -> dict[str, tuple[str, str]]:
    """Parse the credential markdown into {site_name: (account, password)}.

    Rules:
    - skip blank lines, headings (#), blockquote notes (>), placeholders (___ / ---);
    - a line starting with （ or ( is an inline note that voids the current group;
    - a site-name line is "name（url）" or "name(url)" → name is the part before the paren;
    - the first two non-skipped lines after a site-name are account, then password;
    - a group with fewer than two real values is dropped.
    """
    accounts: dict[str, tuple[str, str]] = {}
    current: str | None = None
    vals: list[str] = []

    def _skip(s: str) -> bool:
        if not s:
            return True
        if s.startswith((">", "#", "!")) or s.startswith("<!--"):
            return True
        if re.fullmatch(r"[-_]{2,}", s):  # --- / ___ placeholders
            return True
        return False

    for raw in content.splitlines():
        s = raw.strip()
        if _skip(s):
            continue
        if s.startswith("（") or s.startswith("("):
            # inline note (e.g. "（2026-08-21 已删除）") → void the in-progress group
            current, vals = None, []
            continue
        m = re.match(r"([^（(]+?)\s*[（(]", s)
        if m:  # site-name line
            if current is not None and len(vals) >= 2:
                accounts[current] = (vals[0], vals[1])
            current, vals = m.group(1).strip(), []
            continue
        if current is not None:  # account / password value line
            vals.append(s)

    if current is not None and len(vals) >= 2:
        accounts[current] = (vals[0], vals[1])
    return accounts


def get_account_credential(site_name: str) -> tuple[str, str] | None:
    """Return (account, password) for site_name, or None if not registered.
    Reads + parses the doc once per process (module-level cache)."""
    global _ACCOUNTS_CACHE
    if _ACCOUNTS_CACHE is None:
        try:
            _ACCOUNTS_CACHE = parse_accounts_doc(read_accounts_file())
        except (FileNotFoundError, OSError) as exc:
            # credential doc unavailable → password-login disabled, never crash the batch
            print(f"  accounts file unavailable; password-login disabled: {exc}", flush=True)
            _ACCOUNTS_CACHE = {}
    res = _ACCOUNTS_CACHE.get(site_name)
    if not res:
        if site_name == "0api":
            res = _ACCOUNTS_CACHE.get("sub2api")
        elif site_name == "sub2api":
            res = _ACCOUNTS_CACHE.get("0api")
    return res



from checkin_runner import _runtime as _rt
_rt.register_module(__import__('sys').modules[__name__])
