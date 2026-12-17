"""Local-mode background runner executor extracted from checkin_core.web."""
from __future__ import annotations

import json
import logging
import os
import queue
import signal
import subprocess
import sys
import threading
from pathlib import Path

from checkin_core.store import SystemStore
from checkin_core.web_support.security import _clean_site_name

ROOT = Path(__file__).resolve().parents[2]


class JobExecutor:
    def __init__(
        self,
        store: SystemStore,
        python: str | None = None,
        *,
        start_worker: bool = True,
    ):
        self.store = store
        self.python = python or sys.executable
        self._queue: queue.Queue[tuple[int, list[str]]] = queue.Queue()
        self._worker: threading.Thread | None = None
        if start_worker:
            self._worker = threading.Thread(target=self._work, daemon=True)
            self._worker.start()

    def submit(self, site_names: list[str] | None = None) -> int:
        names = [str(x).strip() for x in (site_names or []) if str(x).strip()]
        job_id = self.store.create_job("site" if names else "all", names)
        self._queue.put((job_id, names))
        return job_id

    def _work(self) -> None:
        while True:
            job_id, names = self._queue.get()
            try:
                self._run(job_id, names)
            except Exception:
                logging.exception("job worker failed for job #%s", job_id)
            finally:
                self._queue.task_done()

    def recover_stale_jobs(self) -> int:
        """Re-enqueue durable queued jobs after a web restart."""
        requeued = 0
        for job in self.store.jobs(limit=200):
            if job.get("status") != "queued":
                continue
            try:
                raw_list = json.loads(job.get("site_names_json") or "[]")
                names = []
                for x in raw_list:
                    try:
                        clean_n = _clean_site_name(x)
                        if "," not in clean_n:
                            names.append(clean_n)
                    except ValueError:
                        pass
            except (TypeError, ValueError):
                names = []
            self._queue.put((int(job["id"]), names))
            requeued += 1
        if requeued:
            print(f"web: requeued {requeued} stale job(s) after restart", flush=True)
        return requeued

    def _terminate_process_tree(self, process: subprocess.Popen, timeout: float = 10.0) -> None:
        """Terminate a runner process and any spawned child processes cross-platform."""
        poll_fn = getattr(process, "poll", None)
        if callable(poll_fn) and poll_fn() is not None:
            return
        if sys.platform == "win32":
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
            except Exception:
                pass
            try:
                process.wait(timeout=timeout)
            except Exception:
                pass
            return

        try:
            _web_mod = sys.modules.get("checkin_core.web")
            _os_mod = getattr(_web_mod, "os", os) if _web_mod is not None else os
            _killpg = getattr(_os_mod, "killpg", None)
            if _killpg is None:
                raise AttributeError("killpg unavailable")
            _killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                _killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=timeout)
            except Exception:
                pass
        except (ProcessLookupError, AttributeError):
            pass
        except Exception:
            try:
                process.kill()
            except Exception:
                pass

    def _run(self, job_id: int, names: list[str]) -> None:
        if not self.store.claim_job(job_id):
            return
        cmd = [self.python, str(ROOT / "stealth_checkin_runner.py"), "--source", "web"]
        if names:
            cmd.extend(["--only", ",".join(names)])
        env = dict(os.environ)
        env.setdefault("DAILY_CHECKIN_DB", str(self.store.path))
        _web_mod = sys.modules.get("checkin_core.web")
        _popen = getattr(getattr(_web_mod, "subprocess", subprocess), "Popen", subprocess.Popen)
        try:
            process = _popen(
                cmd, cwd=ROOT, env=env, text=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                start_new_session=True,
            )
            try:
                stdout, stderr = process.communicate(timeout=7500)
            except subprocess.TimeoutExpired:
                self._terminate_process_tree(process)
                self.store.update_job(
                    job_id, "failed", finished_at=self.store.now(), exit_code=2,
                    message="runner_timeout: process group terminated and reaped",
                )
                return
            result = subprocess.CompletedProcess(
                cmd, process.returncode, stdout=stdout or "", stderr=stderr or ""
            )
            message = (result.stdout + "\n" + result.stderr)[-4000:]
            self.store.update_job(
                job_id, "done" if result.returncode == 0 else "failed",
                finished_at=self.store.now(), exit_code=result.returncode, message=message,
            )
        except Exception as exc:
            logging.exception("runner launch failed (job %s)", job_id)
            try:
                self.store.update_job(
                    job_id, "failed", finished_at=self.store.now(), exit_code=2,
                    message=f"runner failed: {type(exc).__name__}",
                )
            except Exception:
                logging.exception("failed to mark job #%s as failed", job_id)
