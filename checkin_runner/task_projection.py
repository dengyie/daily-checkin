"""Auto-extracted Phase 1 module: checkin_runner.task_projection."""
from __future__ import annotations

import os
import json
import re
import secrets
from datetime import datetime
from pathlib import Path
from typing import Any
from checkin_core.models import evidence_dict
from checkin_core.store import store_from_env

from checkin_runner.config import (
    CHECKIN_LOG_DIR,
    CheckinResult,
    LAST_ATTEMPT_STATUS,
    LAST_RUN_STATUS,
)
from checkin_runner.models import (
    SiteAdapter,
)

def _resolve_default_tasks_dir() -> Path:
    env_dir = (os.environ.get("DAILY_CHECKIN_TASKS_DIR") or "").strip()
    if env_dir:
        return Path(env_dir)
    try:
        from checkin_core.store import obsidian_vault_root
        return Path(obsidian_vault_root()) / "Note" / "Task" / "daily"
    except Exception:
        return Path.home() / "Documents" / "daily-checkin" / "tasks"


DEFAULT_TASKS_DIR = str(_resolve_default_tasks_dir())


def default_task_file_path(day: str | None = None) -> str:
    day = day or datetime.now().strftime("%Y-%m-%d")
    env_dir = (os.environ.get("DAILY_CHECKIN_TASKS_DIR") or "").strip()
    if env_dir:
        return str(Path(env_dir) / f"{day} 每日任务.md")
    try:
        from checkin_core.store import obsidian_daily_task_path
        return str(obsidian_daily_task_path(day))
    except Exception:
        return str(Path(DEFAULT_TASKS_DIR) / f"{day} 每日任务.md")


def _reset_daily_task_content(
    content: str, day: str, excluded_sites: set[str] | None = None
) -> str:
    """
    Build a fresh daily note from a previous day's file:
    - drop lines belonging to tombstoned/excluded sites
    - open all remaining #task #日常 checkboxes
    - strip #auto-fail / trailing ✅ dates
    - refresh 雅思学习 date line
    """
    out_lines: list[str] = []
    excluded = set(excluded_sites or ())
    for line in content.splitlines(keepends=True):
        raw = line.rstrip("\n\r")
        nl = "\n" if line.endswith("\n") else ""
        if re.match(r"^\s*-\s*\[[ xX]\]\s*", raw) and "#task" in raw and "#日常" in raw:
            if excluded:
                m_link = re.search(r"\[([^\]]+)\]\((https?://[^)]+)\)", raw) or re.search(r"#日常[^\n]*\[([^\]]+)\]", raw) or re.search(r"#task[^\n]*\[([^\]]+)\]", raw)
                if m_link and m_link.group(1).strip() in excluded:
                    continue
            # force open checkbox
            raw = re.sub(r"^(\s*-\s*)\[[ xX]\]", r"\1[ ]", raw, count=1)
            # drop auto-fail tags
            raw = re.sub(r"\s+#auto-fail:\S+", "", raw)
            # drop completion emoji+date suffixes
            raw = re.sub(r"\s+✅\s*\d{4}-\d{2}-\d{2}\b", "", raw)
            # 雅思学习 date stamp
            if "雅思" in raw:
                if re.search(r"雅思学习\s+\d{4}-\d{2}-\d{2}", raw):
                    raw = re.sub(
                        r"(雅思学习)\s+\d{4}-\d{2}-\d{2}",
                        rf"\1 {day}",
                        raw,
                    )
                else:
                    raw = re.sub(r"(雅思学习)\s*$", rf"\1 {day}", raw)
            out_lines.append(raw.rstrip() + nl)
        else:
            out_lines.append(line if line.endswith("\n") or not nl else line + nl)
    text = "".join(out_lines)
    if not text.endswith("\n"):
        text += "\n"
    return text


def find_seed_daily_task(tasks_dir: str | Path, before_day: str) -> Path | None:
    """Most recent `{YYYY-MM-DD} 每日任务.md` strictly before before_day."""
    d = Path(tasks_dir)
    if not d.is_dir():
        return None
    best: Path | None = None
    best_day = ""
    for pth in d.glob("* 每日任务.md"):
        m = re.match(r"^(\d{4}-\d{2}-\d{2})\s+每日任务\.md$", pth.name)
        if not m:
            continue
        day = m.group(1)
        if day < before_day and day > best_day:
            best_day = day
            best = pth
    return best


def ensure_daily_task_file(
    path: str, day: str | None = None, excluded_sites: set[str] | None = None
) -> tuple[str, bool]:
    """
    Return (content, created).
    If path missing: seed from latest previous daily note (reset checkboxes, filter deleted sites).
    Never invent an empty catalog — no seed → raise FileNotFoundError.
    """
    target = Path(path)
    day = day or datetime.now().strftime("%Y-%m-%d")
    if target.is_file():
        return target.read_text(encoding="utf-8"), False

    if excluded_sites is None:
        try:
            from checkin_core.store import store_from_env
            excluded_sites = store_from_env().get_deleted_site_names()
        except Exception:
            excluded_sites = set()

    seed = find_seed_daily_task(target.parent, day)
    if seed is None:
        # also try Archive sibling
        archive = target.parent.parent / "Archive"
        seed = find_seed_daily_task(archive, day) if archive.is_dir() else None
    if seed is None:
        raise FileNotFoundError(
            f"no seed daily task to create {target.name} under {target.parent}"
        )

    raw = seed.read_text(encoding="utf-8")
    content = _reset_daily_task_content(raw, day, excluded_sites=excluded_sites)
    target.parent.mkdir(parents=True, exist_ok=True)
    persist_task_file(str(target), content)
    print(f"Created daily task from seed {seed.name} → {target.name}", flush=True)
    return content, True


def parse_open_tasks(tasks_content: str) -> list[tuple[str, str]]:
    out = []
    for line in tasks_content.splitlines():
        if not re.match(r"^\s*-\s*\[\s\]\s*", line):
            continue
        if "#task" not in line or "#日常" not in line:
            continue
        m = re.search(r"\[([^\]]+)\]\((https?://[^)]+)\)", line)
        if m:
            out.append((m.group(1).strip(), m.group(2).strip()))
            continue
        m2 = re.search(r"\[([^\]]+)\]", line)
        if m2:
            out.append((m2.group(1).strip(), ""))
    return out


def parse_all_daily_tasks(tasks_content: str) -> list[tuple[str, str, bool]]:
    """Parse all Obsidian daily check-in rows for bidirectional import."""
    out: list[tuple[str, str, bool]] = []
    for line in tasks_content.splitlines():
        mbox = re.match(r"^\s*-\s*\[([ xX])\]\s*", line)
        if not mbox or "#task" not in line or "#日常" not in line:
            continue
        link = re.search(r"\[([^\]]+)\]\((https?://[^)]+)\)", line)
        if not link:
            continue
        name, url = link.group(1).strip(), link.group(2).strip()
        if name and not name.startswith("雅思"):
            out.append((name, url, mbox.group(1).lower() == "x"))
    return out


def mark_task_done(tasks_content: str, name: str) -> tuple[str, bool]:
    """
    Flip open checkbox to [x] for this site name.
    Returns (new_content, changed).
    """
    if re.search(
        rf"(?m)^\s*-\s*\[[xX]\]\s*#task\s*#日常\s*\[{re.escape(name)}\]",
        tasks_content,
    ):
        return tasks_content, False

    patterns = [
        rf"(?m)^(\s*-\s*)\[\s\](\s*#task\s*#日常\s*\[{re.escape(name)}\]\([^)]*\).*)",
        rf"(?m)^(\s*-\s*)\[\s\](\s*#task\s*#日常\s*\[{re.escape(name)}\].*)",
        rf"(?m)^(\s*-\s*)\[\s\](\s*#task\s*#日常[^\n]*\[{re.escape(name)}\].*)",
    ]
    for pat in patterns:
        new, n = re.subn(pat, r"\1[x]\2", tasks_content, count=1)
        if n:
            new = clear_auto_fail(new, name)
            # also strip auto-fail if still present on the marked line
            new = re.sub(
                rf"(?m)^(\s*-\s*\[[xX]\]\s*#task\s*#日常\s*\[{re.escape(name)}\].*?)(\s+#auto-fail:\S+)",
                r"\1",
                new,
            )
            return new, True
    return tasks_content, False


def mark_task_failed(tasks_content: str, name: str, reason: str) -> tuple[str, bool]:
    """
    Annotate open task line with auto-fail note (keep checkbox open for manual fix).
    Format: ... #auto-fail:reason
    """
    reason = re.sub(r"\s+", "_", (reason or "fail").strip())[:60]
    reason = re.sub(r"[^\w\-.:]", "", reason) or "fail"
    lines = tasks_content.splitlines(keepends=True)
    changed = False
    out = []
    pat = re.compile(
        rf"^(\s*-\s*\[\s\]\s*#task\s*#日常\s*\[{re.escape(name)}\](?:\([^)]*\))?.*?)(?:\s+#auto-fail:[^\n]*)?(\s*)$"
    )
    for line in lines:
        m = pat.match(line.rstrip("\n\r"))
        if m and not changed:
            nl = "\n" if line.endswith("\n") else ""
            out.append(f"{m.group(1).rstrip()} #auto-fail:{reason}{nl}")
            changed = True
        else:
            out.append(line)
    return "".join(out), changed


def persist_task_file(path: str, content: str) -> None:
    """Atomic write (tmp + replace) for iCloud/Obsidian safety."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        tmp.write_text(content, encoding="utf-8")
        tmp.replace(target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def load_task_file(path: str) -> str:
    """Read latest task file from disk (prefer live Obsidian edits over stale memory)."""
    return Path(path).read_text(encoding="utf-8")


def validate_task_projection_sink(
    path: str, content: str, target_names: list[str]
) -> str | None:
    """Validate the durable task sink before any browser side effect.

    The check deliberately uses the same task parser/line contract as the
    projection functions.  A writable file without matching rows is not a
    usable sink for the selected run.
    """
    target = Path(path)
    probe = target.with_name(target.name + ".projection-preflight.tmp")
    try:
        if not target.is_file():
            return f"task_file_missing:{path}"
        if not target.parent.is_dir():
            return f"task_file_parent_missing:{target.parent}"
        # Validate the exact file that will be re-read later, not only the
        # in-memory copy loaded during startup.
        live = target.read_text(encoding="utf-8")
        if live != content:
            content = live
        # Atomic replacement needs a writable parent.  Use an exclusive,
        # immediately removed probe so no task content is modified.  Only
        # unlink the probe we actually created — a pre-existing probe is a
        # real collision and must surface as an error, not be cleaned here.
        fd = os.open(str(probe), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.close(fd)
        finally:
            try:
                probe.unlink()
            except OSError:
                pass
    except FileExistsError:
        return f"task_projection_preflight_collision:{probe}"
    except (OSError, UnicodeError) as exc:
        return f"task_projection_unavailable:{type(exc).__name__}"

    if target_names:
        # 投影行可能已被勾选(该站已完成/手动确认),这仍是一行可用投影:
        # 重跑时 apply_task_success 只需清除 #auto-fail,不必再翻 checkbox。
        # 只认「未勾选」行会让 --only 重跑已完成站(含 Web 面板单站重跑)恒被判
        # task_projection_missing 而拒绝运行(2026-10-29 nailao 实测)。
        rows = {name for name, _url, _done in parse_all_daily_tasks(content)}
        missing = [name for name in target_names if name not in rows]
        if missing:
            return f"task_projection_missing:{missing[0]}"
    return None


def apply_task_success(path: str, name: str) -> tuple[str, bool]:
    """Re-read file, mark done, strip #auto-fail, persist if dirty.

    Returns (content, changed). ``changed`` is True when checkbox flipped
    OR leftover #auto-fail was cleared (already-[x] path must still write).
    """
    content = load_task_file(path)
    content, flipped = mark_task_done(content, name)
    cleaned = clear_auto_fail(content, name)
    dirty = flipped or (cleaned != content)
    if dirty:
        persist_task_file(path, cleaned)
    return cleaned, dirty


def apply_task_failure(path: str, name: str, reason: str) -> tuple[str, bool]:
    """Re-read file, annotate #auto-fail, persist. Returns (content, changed)."""
    content = load_task_file(path)
    content, changed = mark_task_failed(content, name, reason)
    if changed:
        persist_task_file(path, content)
    return content, changed


def exit_code_from_results(results: list[CheckinResult], *, hard_error: int | None = None) -> int:
    """
    Process exit codes for cron:
      0 = all OK/ALREADY (or nothing to do — caller decides)
      1 = at least one FAIL among results
      2 = hard infra error (no seed / CDP connect / etc.)
    """
    if hard_error is not None:
        return int(hard_error)
    if any(r.status == "FAIL" for r in results):
        return 1
    return 0


def finalize_batch_status(
    results: list[CheckinResult], hard_error: tuple[int, str] | None = None,
) -> tuple[int, str]:
    """A hard infrastructure failure always outranks prior successful items."""
    if hard_error is not None:
        return int(hard_error[0]), str(hard_error[1])
    return exit_code_from_results(results), "done"


def parse_auto_fail_tasks(tasks_content: str) -> list[tuple[str, str]]:
    """Open tasks that already carry #auto-fail:… (for --retry-auto-fail)."""
    out = []
    for line in tasks_content.splitlines():
        if not re.match(r"^\s*-\s*\[\s\]\s*", line):
            continue
        if "#task" not in line or "#日常" not in line:
            continue
        if "#auto-fail:" not in line:
            continue
        m = re.search(r"\[([^\]]+)\]\((https?://[^)]+)\)", line)
        if m:
            out.append((m.group(1).strip(), m.group(2).strip()))
            continue
        m2 = re.search(r"\[([^\]]+)\]", line)
        if m2:
            out.append((m2.group(1).strip(), ""))
    return out


def is_manual_row(r: dict[str, Any]) -> bool:
    """判定任务行是否属于人工签到 (checkin_mode='manual' 权威优先，未设定模式时兜底兼容 tags 包含 manual)."""
    mode = (r.get("checkin_mode") or "").strip().lower()
    if mode == "manual":
        return True
    if mode == "auto":
        return False
    tags = r.get("tags") or ""
    tags_set = {t.strip().lower() for t in tags.split(",") if t.strip()}
    return "manual" in tags_set


def select_retry_auto_fail_rows(
    system_rows: list[dict[str, Any]], tasks_content: str,
) -> list[dict[str, Any]]:
    """Select enabled failed-retry candidates from the current unchecked note."""
    tagged = {name for name, _ in parse_auto_fail_tasks(tasks_content)}
    return [
        row for row in system_rows
        if row.get("enabled", 1) and row.get("name") in tagged
    ]


def select_db_failed_rows(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """SQLite-authoritative fallback for --retry-auto-fail when the Obsidian
    projection is unavailable: today's rows that actually failed (with a
    non-empty last_reason), so a prior silent no-op can't strand them."""
    return [
        r for r in tasks
        if r.get("status") == "failed" and (r.get("last_reason") or "").strip()
    ]


def resolved_target_site_names(
    run_scope: str, pending: list[SiteAdapter],
) -> list[str]:
    """Return the actual resolved site set for targeted-run audit state."""
    return [adapter.name for adapter in pending] if run_scope == "targeted" else []


def filter_unhealthy_rows(rows: list[dict[str, Any]], *, force: bool = False) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Suppress durable deterministic failures for unfiltered runs."""
    if force:
        return rows, []
    runnable: list[dict[str, Any]] = []
    suppressed: list[dict[str, Any]] = []
    for row in rows:
        if row.get("site_health_status") == "suppressed":
            suppressed.append(row)
        else:
            runnable.append(row)
    return runnable, suppressed


def record_site_health_best_effort(store, name: str, result: CheckinResult) -> bool:
    """Persist auxiliary health metadata without changing business semantics."""
    try:
        store.record_site_health(name, result.status, result.reason)
        return True
    except Exception as exc:
        print(
            f"  ! site health update failed [{name}]: {type(exc).__name__}",
            flush=True,
        )
        return False


def clear_auto_fail(tasks_content: str, name: str) -> str:
    """Remove #auto-fail:… tag after success."""
    return re.sub(
        rf"(?m)^(\s*-\s*\[[ xX]\]\s*#task\s*#日常\s*\[{re.escape(name)}\](?:\([^)]*\))?.*?)(\s+#auto-fail:\S+)",
        r"\1",
        tasks_content,
    )


# Field allowlist for the JSONL history log. Explicit allowlist (not asdict)
# so a future evidence field carrying a token/secret can never land on disk.
# Nested evidence goes through evidence_dict (type-guarded, rejects arbitrary).
_LOG_SCALAR_FIELDS = (
    "status", "reason", "detail", "site", "adapter", "marked",
    "provider", "stage", "pre_state", "post_state", "transition", "attribution",
    "business_status", "business_reason", "projection_status", "projection_reason",
)


_LOG_MAX_FIELD_LEN = 240


def _log_trim(v: str) -> str:
    s = str(v or "")
    return s[:_LOG_MAX_FIELD_LEN]


def append_checkin_log(result: CheckinResult, day: str | None = None) -> None:
    """Append one JSON line (Metapi-style history, no DB)."""
    day = day or datetime.now().strftime("%Y-%m-%d")
    log_dir = CHECKIN_LOG_DIR
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        path = log_dir / f"{day}.jsonl"
        payload: dict[str, Any] = {
            name: _log_trim(getattr(result, name, ""))
            for name in _LOG_SCALAR_FIELDS
        }
        payload["latency_ms"] = int(getattr(result, "latency_ms", 0) or 0)
        payload["action"] = evidence_dict(result.action)
        payload["confirmation"] = evidence_dict(result.confirmation)
        payload["identity"] = evidence_dict(result.identity)
        payload["balance"] = evidence_dict(result.balance)
        payload["ts"] = datetime.now().isoformat(timespec="seconds")
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(payload, ensure_ascii=False) + "\n")
    except Exception as e:
        print(f"  ! log write failed: {e}", flush=True)


def write_last_run_status(
    *,
    exit_code: int,
    cdp: dict | None,
    results: list[CheckinResult] | None,
    reason: str = "",
    source: str = "cli",
    mode: str = "business",
    scope: str = "full",
    target_sites: list[str] | None = None,
    update_business_run: bool = True,
    telemetry: dict[str, Any] | None = None,
) -> None:
    """Atomically record every attempt and, when applicable, the business run."""
    ok = sum(1 for r in (results or []) if r.status == "OK")
    already = sum(1 for r in (results or []) if r.status == "ALREADY")
    fail = sum(1 for r in (results or []) if r.status == "FAIL")
    attribution_counts: dict[str, int] = {}
    evidence_counts: dict[str, int] = {}
    failure_counts: dict[str, int] = {}
    projection_failure_counts: dict[str, int] = {}
    for result in results or []:
        key = result.attribution or "legacy_unknown"
        attribution_counts[key] = attribution_counts.get(key, 0) + 1
    for result in results or []:
        if result.confirmation is not None:
            key = result.confirmation.kind
            evidence_counts[key] = evidence_counts.get(key, 0) + 1
        if result.status == "FAIL":
            key = result.reason or "unknown"
            failure_counts[key] = failure_counts.get(key, 0) + 1
        if result.projection_status == "failed":
            key = (result.projection_reason or "projection_failed").split(":")[0]
            projection_failure_counts[key] = projection_failure_counts.get(key, 0) + 1
    payload = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "exit": int(exit_code),
        "reason": reason or ("ok" if exit_code == 0 else "fail"),
        "source": source,
        "mode": mode,
        "scope": scope,
        "target_sites": sorted(target_sites or []),
        "cdp": {
            "http": (cdp or {}).get("http"),
            "headless": (cdp or {}).get("headless"),
            "pid": (cdp or {}).get("pid"),
            "port": (cdp or {}).get("port"),
        },
        "ok": ok,
        "already": already,
        "fail": fail,
        "total": ok + already + fail,
        "fail_sites": [r.site for r in (results or []) if r.status == "FAIL"],
        "evidence_counts": evidence_counts,
        "attribution_counts": attribution_counts,
        "failure_counts": failure_counts,
        "projection_failure_counts": projection_failure_counts,
    }
    if telemetry:
        payload["telemetry"] = dict(telemetry)
    try:
        LAST_ATTEMPT_STATUS.parent.mkdir(parents=True, exist_ok=True)
        targets = [LAST_ATTEMPT_STATUS]
        if update_business_run:
            targets.append(LAST_RUN_STATUS)
        for target in targets:
            tmp = target.with_name(f".{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
            try:
                tmp.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")
                tmp.replace(target)
            finally:
                if tmp.exists():
                    try:
                        tmp.unlink()
                    except OSError:
                        pass
    except Exception as e:
        print(f"  ! last-run status write failed: {e}", flush=True)


def classify_run_scope(args, only: set[str]) -> tuple[str, list[str]]:
    """Only an unfiltered default-task batch may replace the full-run summary."""
    targeted = bool(only or args.retry_auto_fail or args.task_file)
    return ("targeted" if targeted else "full"), sorted(only)


def should_update_business_run(scope: str, source: str) -> bool:
    """Only cron/CLI full batches are the authoritative full-run summary.

    A web-triggered "run all" is a full batch in shape, but it is a manual
    maintenance/firefight action: it must not overwrite the daily cron full
    summary in last-run.json (the UI already tracks jobs + runs in SQLite and
    last-attempt.json is always updated). Returns False for any web source so a
    manual web rerun can never mask the scheduled batch result.
    """
    return scope == "full" and source != "web"



def reload_task_projection_env() -> dict[str, object]:
    global DEFAULT_TASKS_DIR
    DEFAULT_TASKS_DIR = str(_resolve_default_tasks_dir())
    return {"DEFAULT_TASKS_DIR": DEFAULT_TASKS_DIR}


from checkin_runner import _runtime as _rt
_rt.register_module(__import__('sys').modules[__name__])
