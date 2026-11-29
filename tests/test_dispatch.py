from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from checkin_core.dispatch import (
    DEFAULT_NODE,
    DeliveryWorker,
    DispatchStore,
    dispatch_db_path,
    dispatch_mode,
    hash_token,
)

ROOT = Path(__file__).resolve().parents[1]

STORE_DIR = Path(__file__).resolve().parents[1]


class DispatchStoreTests(unittest.TestCase):
    def setUp(self):
        self.td = TemporaryDirectory()
        self.store = DispatchStore(Path(self.td.name) / "dispatch.db")

    def tearDown(self):
        self.td.cleanup()

    def test_enqueue_and_jobs_shape_matches_legacy(self):
        job_id = self.store.enqueue("site", site_names=["伏枥"], node="mac")
        jobs = self.store.jobs(10)
        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        # Frontend renderQueueView compatibility: legacy column names.
        for key in ("id", "kind", "site_names_json", "status", "created_at",
                    "started_at", "finished_at", "exit_code", "message"):
            self.assertIn(key, job)
        self.assertEqual(job["id"], job_id)
        self.assertEqual(job["kind"], "site")
        self.assertEqual(job["status"], "queued")
        self.assertIsNone(job["exit_code"])
        self.assertEqual(job["sites"], ["伏枥"])
        self.assertEqual(job["node"], "mac")

    def test_enqueue_rejects_unknown_kind(self):
        with self.assertRaises(ValueError):
            self.store.enqueue("explode")

    def test_mark_delivered_cas(self):
        job_id = self.store.enqueue("all", node="mac")
        self.assertTrue(self.store.mark_delivered(job_id))
        # Second delivery of the same queued row must not happen (CAS).
        self.assertFalse(self.store.mark_delivered(job_id))
        job = self.store.get_job(job_id)
        self.assertEqual(job["status"], "running")
        self.assertIsNotNone(job["started_at"])
        # Attempts are cumulative across claim/retry cycles (not zeroed here).
        self.assertEqual(job["delivery_attempts"], 0)

    def test_finish_ownership_and_status_guard(self):
        job_id = self.store.enqueue("site", site_names=["A"], node="mac")
        # Wrong node ownership is rejected even from 'queued' (forged callback).
        self.assertFalse(self.store.finish(job_id, "home-win", "done", 0, "forged"))
        self.assertEqual(self.store.get_job(job_id)["status"], "queued")
        # Owner may finish from 'queued': a fast node's result callback can beat
        # the panel's mark_delivered sweep (real race fixed 2026-11-06).
        self.assertTrue(self.store.finish(job_id, "mac", "done", 0, "[A] ALREADY (4.6s)"))
        # Terminal state is exactly-once — a second callback (or late delivery
        # CAS) must not rewrite it.
        self.assertFalse(self.store.finish(job_id, "mac", "failed", 2, "double"))
        self.assertFalse(self.store.mark_delivered(job_id))
        job = self.store.get_job(job_id)
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["exit_code"], 0)
        self.assertIn("ALREADY", job["message"])
        self.assertIsNotNone(job["finished_at"])

    def test_revert_delivery_returns_job_to_queue(self):
        job_id = self.store.enqueue("site", site_names=["A"], node="mac")
        self.store.mark_delivered(job_id)
        self.assertTrue(self.store.revert_delivery(job_id))
        job = self.store.get_job(job_id)
        self.assertEqual(job["status"], "queued")
        self.assertIsNone(job["started_at"])
        # Revert leaves terminal states untouched (node result won the race).
        self.assertTrue(self.store.finish(job_id, "mac", "done", 0, "fast"))
        self.assertFalse(self.store.revert_delivery(job_id))
        self.assertEqual(self.store.get_job(job_id)["status"], "done")

    def test_finish_rejects_invalid_status_and_truncates_message(self):
        job_id = self.store.enqueue("manual", payload={"site": "pmcat", "day": "2026-11-06"})
        with self.assertRaises(ValueError):
            self.store.finish(job_id, "mac", "running", 0, "")
        self.store.mark_delivered(job_id)
        long_msg = "x" * 9000
        self.assertTrue(self.store.finish(job_id, "mac", "failed", 2, long_msg))
        self.assertLessEqual(len(self.store.get_job(job_id)["message"]), 4000)

    def test_delivery_attempts_auto_fail(self):
        job_id = self.store.enqueue("site", site_names=["A"], node="mac")
        for _ in range(3):
            attempts = self.store.increment_delivery_attempt(job_id, max_attempts=3)
        self.assertEqual(attempts, 3)
        job = self.store.get_job(job_id)
        self.assertEqual(job["status"], "failed")
        self.assertIn("delivery_failed", job["message"])
        self.assertEqual(job["exit_code"], 2)

    def test_evidence_routing_precedence_and_ambiguity(self):
        """2026-11-30 D1: node_for_site_with_evidence routes by pin first,
        then provider evidence (exactly one registered owner), and never
        guesses when evidence is ambiguous or the owning node is unregistered.
        Live misses this fixes: hiyo-2 / relayfor / apikey.casa-2."""
        self.store.add_node("mac", "http://mac:8766")
        self.store.add_node("win", "http://win:8766")

        def _provider():
            return {
                "mac": {"pinned-mac", "shared"},
                "win": {"hiyo-2", "shared"},
            }

        store = DispatchStore(Path(self.td.name) / "dispatch.db",
                              node_sites_provider=_provider)
        # Evidence: hiyo-2 runs only on win → route to win even without a pin
        # or a _win naming convention.
        self.assertEqual(store.node_for_site_with_evidence("hiyo-2"), "win")
        # Pin wins over evidence.
        store.set_site_node("pinned-mac", "mac")
        self.assertEqual(store.node_for_site_with_evidence("pinned-mac"), "mac")
        # Ambiguous (two nodes claim "shared") → no evidence guess, None.
        self.assertIsNone(store.node_for_site_with_evidence("shared"))
        # Unknown site everywhere → None.
        self.assertIsNone(store.node_for_site_with_evidence("ghost-site"))
        # Empty name → None.
        self.assertIsNone(store.node_for_site_with_evidence("  "))
        # Provider raising must not crash — falls back to None.
        def _boom():
            raise RuntimeError("provider down")
        boom_store = DispatchStore(Path(self.td.name) / "boom.db",
                                   node_sites_provider=_boom)
        self.assertIsNone(boom_store.node_for_site_with_evidence("hiyo-2"))
        # Unregistered owner is not a route target.
        def _ghost_owner():
            return {"ghost-node": {"orphan-site"}}
        ghost_store = DispatchStore(Path(self.td.name) / "ghost.db",
                                    node_sites_provider=_ghost_owner)
        self.assertIsNone(ghost_store.node_for_site_with_evidence("orphan-site"))

    def test_supersede_stale_propagation_jobs(self):
        """2026-11-30 review F2: a newer click must win over an older queued
        propagation job for the same (site, day) — otherwise exponential
        backoff can deliver the older job last and overwrite the user's
        latest decision."""
        j1 = self.store.enqueue(
            "manual", payload={"site": "a", "day": "2026-11-30", "action": "mark_done"}
        )
        j2 = self.store.enqueue(
            "manual", payload={"site": "a", "day": "2026-11-30", "action": "revert"}
        )
        self.assertEqual(self.store.supersede_stale_propagation_jobs(j2), 1)
        self.assertEqual(self.store.get_job(j1)["status"], "failed")
        self.assertIn("superseded", self.store.get_job(j1)["message"])
        self.assertEqual(self.store.get_job(j2)["status"], "queued")
        # A different day is unaffected.
        j3 = self.store.enqueue(
            "manual", payload={"site": "a", "day": "2026-12-01", "action": "mark_done"}
        )
        self.assertEqual(self.store.supersede_stale_propagation_jobs(j3), 0)
        self.assertEqual(self.store.get_job(j3)["status"], "queued")
        # delete_site jobs are keyed by site only (no day).
        d1 = self.store.enqueue("delete_site", payload={"site": "b", "ignore_missing": True})
        d2 = self.store.enqueue("delete_site", payload={"site": "b", "ignore_missing": True})
        self.assertEqual(self.store.supersede_stale_propagation_jobs(d2), 1)
        self.assertEqual(self.store.get_job(d1)["status"], "failed")
        self.assertEqual(self.store.get_job(d2)["status"], "queued")

    def test_superseded_before_delivery_gate(self):
        """Delivery-time gate catches a same-target job enqueued after the
        enqueue-time supersede pass (two rapid clicks between sweeps)."""
        j1 = self.store.enqueue(
            "manual", payload={"site": "a", "day": "2026-11-30", "action": "mark_done"}
        )
        j2 = self.store.enqueue(
            "manual", payload={"site": "a", "day": "2026-11-30", "action": "revert"}
        )
        # Skip the enqueue-time pass; simulate the delivery-time scan.
        self.assertTrue(self.store.superseded_before_delivery(self.store.get_job(j1)))
        self.assertEqual(self.store.get_job(j1)["status"], "failed")
        self.assertEqual(self.store.get_job(j2)["status"], "queued")
        # Non-propagation jobs are never gated.
        site_job = self.store.enqueue("site", site_names=["a"])
        self.assertFalse(self.store.superseded_before_delivery(self.store.get_job(site_job)))

    def test_reenqueue_cooled_propagation(self):
        """2026-11-30 review F4: a delivery_failed propagation job earns a
        bounded retry after cooldown; superseded jobs are never retried."""
        j1 = self.store.enqueue(
            "manual", payload={"site": "a", "day": "2026-11-30", "action": "mark_done"}
        )
        # Drive to exhaustion so the message carries |retry=0.
        for _ in range(3):
            self.store.increment_delivery_attempt(j1, max_attempts=3)
        self.assertEqual(self.store.get_job(j1)["status"], "failed")
        self.assertIn("retry=0", self.store.get_job(j1)["message"])
        # Not cooled yet → no requeue.
        self.assertEqual(self.store.reenqueue_cooled_propagation(cooldown_s=900), [])
        # Backdate finished_at past the cooldown.
        old = (datetime.now() - timedelta(seconds=1000)).strftime("%Y-%m-%dT%H:%M:%S")
        with self.store.connect() as db:
            db.execute("UPDATE dispatch_jobs SET finished_at=? WHERE id=?", (old, j1))
        self.assertEqual(self.store.reenqueue_cooled_propagation(cooldown_s=900), [j1])
        job = self.store.get_job(j1)
        self.assertEqual(job["status"], "queued")
        self.assertEqual(job["delivery_attempts"], 0)
        self.assertIn("retry round 1", job["message"])
        # Exhaust again; second round requeues, then abandoned.
        for _ in range(3):
            self.store.increment_delivery_attempt(j1, max_attempts=3)
        with self.store.connect() as db:
            db.execute("UPDATE dispatch_jobs SET finished_at=? WHERE id=?", (old, j1))
        self.assertEqual(self.store.reenqueue_cooled_propagation(cooldown_s=900, max_rounds=2), [j1])
        for _ in range(3):
            self.store.increment_delivery_attempt(j1, max_attempts=3)
        with self.store.connect() as db:
            db.execute("UPDATE dispatch_jobs SET finished_at=? WHERE id=?", (old, j1))
        self.assertEqual(self.store.reenqueue_cooled_propagation(cooldown_s=900, max_rounds=2), [])
        self.assertIn("abandoned", self.store.get_job(j1)["message"])
        # A superseded job is never retried.
        j2 = self.store.enqueue(
            "manual", payload={"site": "b", "day": "2026-11-30", "action": "mark_done"}
        )
        for _ in range(3):
            self.store.increment_delivery_attempt(j2, max_attempts=3)
        with self.store.connect() as db:
            db.execute(
                "UPDATE dispatch_jobs SET finished_at=?, message=? WHERE id=?",
                (old, "superseded: newer job wins", j2),
            )
        self.assertEqual(self.store.reenqueue_cooled_propagation(cooldown_s=900), [])

    def test_reap_stale_running(self):
        job_id = self.store.enqueue("all", node="mac")
        # Fresh running job must survive the reaper.
        self.store.mark_delivered(job_id)
        self.assertEqual(self.store.reap_stale_running(max_age_s=7200), [])
        # Backdate started_at beyond the window → reaped with clear message.
        old = (datetime.now() - timedelta(seconds=7300)).strftime("%Y-%m-%dT%H:%M:%S")
        with self.store.connect() as db:
            db.execute("UPDATE dispatch_jobs SET started_at=? WHERE id=?", (old, job_id))
        reaped = self.store.reap_stale_running(max_age_s=7200)
        self.assertEqual(reaped, [job_id])
        job = self.store.get_job(job_id)
        self.assertEqual(job["status"], "failed")
        self.assertIn("node_timeout", job["message"])

    def test_nodes_token_and_heartbeat(self):
        token = self.store.add_node("mac", "http://10.144.144.100:9777")
        self.assertTrue(token)
        # Token resolves back to the node; wrong token resolves to nothing.
        self.assertEqual(self.store.verify_node_token(token), "mac")
        self.assertIsNone(self.store.verify_node_token("wrong"))
        self.assertIsNone(self.store.verify_node_token(""))
        # Node listing must never leak token material.
        for node in self.store.nodes():
            self.assertNotIn("token", node)
            self.assertNotIn("token_hash", node)
            self.assertFalse(node["online"])
        self.assertTrue(self.store.heartbeat("mac"))
        self.assertTrue(self.store.nodes()[0]["online"])
        # A beat within the online window (750s, must cover the 300s agent
        # cadence + clock skew) keeps the node online.
        old = (datetime.now() - timedelta(seconds=600)).strftime("%Y-%m-%dT%H:%M:%S")
        with self.store.connect() as db:
            db.execute("UPDATE dispatch_nodes SET last_seen_at=? WHERE name='mac'", (old,))
        self.assertTrue(self.store.nodes()[0]["online"])
        # Only beats older than the window go dark.
        older = (datetime.now() - timedelta(seconds=900)).strftime("%Y-%m-%dT%H:%M:%S")
        with self.store.connect() as db:
            db.execute("UPDATE dispatch_nodes SET last_seen_at=? WHERE name='mac'", (older,))
        self.assertFalse(self.store.nodes()[0]["online"])
        # Duplicate registration is rejected.
        with self.assertRaises(ValueError):
            self.store.add_node("mac", "http://other:1")
        self.assertTrue(self.store.remove_node("mac"))
        self.assertIsNone(self.store.verify_node_token(token))

    def test_default_node(self):
        self.assertEqual(self.store.default_node(), DEFAULT_NODE)
        self.store.add_node("home-win", "http://10.144.144.10:9777")
        self.store.add_node("mac", "http://10.144.144.100:9777")
        # First registered node wins as the default target.
        self.assertEqual(self.store.default_node(), "home-win")

    def test_hash_token_is_sha256_hex(self):
        import hashlib
        self.assertEqual(hash_token("abc"), hashlib.sha256(b"abc").hexdigest())


class DeliveryWorkerTests(unittest.TestCase):
    def setUp(self):
        self.td = TemporaryDirectory()
        self.store = DispatchStore(Path(self.td.name) / "dispatch.db")

    def tearDown(self):
        self.td.cleanup()

    def test_sweep_pushes_queued_and_marks_running(self):
        token = self.store.add_node("mac", "http://10.144.144.100:9777")
        job_id = self.store.enqueue("site", site_names=["伏枥"], node="mac")
        delivered = []

        def fake_deliver(job, node, timeout_s):
            delivered.append((job["id"], node["name"], node["base_url"], job["sites"]))
            return True

        worker = DeliveryWorker(self.store, deliver_fn=fake_deliver, start_worker=False)
        pushed = worker.sweep()
        self.assertEqual(pushed, 1)
        self.assertEqual(delivered, [(job_id, "mac", "http://10.144.144.100:9777", ["伏枥"])])
        job = self.store.get_job(job_id)
        self.assertEqual(job["status"], "running")

    def test_sweep_keeps_job_queued_on_node_unreachable(self):
        self.store.add_node("mac", "http://10.144.144.100:9777")
        job_id = self.store.enqueue("all", node="mac")
        worker = DeliveryWorker(
            self.store, deliver_fn=lambda *a: (False, "tunnel down"), max_attempts=3, start_worker=False,
            retry_backoff=False,
        )
        self.assertEqual(worker.sweep(), 0)
        job = self.store.get_job(job_id)
        self.assertEqual(job["status"], "queued")
        self.assertEqual(job["delivery_attempts"], 1)
        # 2026-11-17: the failure reason is surfaced on the job row so the
        # panel queue view shows why the job is stuck instead of an empty
        # message next to a growing attempts counter.
        self.assertEqual(job["message"], "tunnel down")
        # Exhaust attempts → auto-failed with delivery_failed.
        for _ in range(2):
            worker.sweep()
        final = self.store.get_job(job_id)
        self.assertEqual(final["status"], "failed")
        self.assertIn("delivery_failed", final["message"])

    def test_sweep_success_clears_stale_failure_hint(self):
        self.store.add_node("mac", "http://10.144.144.100:9777")
        job_id = self.store.enqueue("all", node="mac")
        self.store.record_delivery_message(job_id, "tunnel down")
        flip = {"fail_first": True}

        def fake_deliver(job, node, timeout_s):
            if flip["fail_first"]:
                flip["fail_first"] = False
                return (False, "tunnel down")
            return (True, "")

        worker = DeliveryWorker(self.store, deliver_fn=fake_deliver, start_worker=False)
        self.assertEqual(worker.sweep(), 0)
        self.assertEqual(self.store.get_job(job_id)["message"], "tunnel down")
        # Bypass the 30s first-retry backoff before the successful pass.
        last = (datetime.now() - timedelta(seconds=31)).strftime("%Y-%m-%dT%H:%M:%S")
        with self.store.connect() as db:
            db.execute(
                "UPDATE dispatch_jobs SET last_delivery_at=? WHERE id=?", (last, job_id)
            )
        self.assertEqual(worker.sweep(), 1)
        job = self.store.get_job(job_id)
        self.assertEqual(job["status"], "running")
        self.assertEqual(job["message"], "", "successful push must clear the stale failure hint")

    def test_sweep_backs_off_failing_push(self):
        """A repeatedly failing push is retried with exponential backoff
        instead of every sweep (2026-11-12: quiet-window storm pushed one
        manual job 19 times before acceptance)."""
        self.store.add_node("mac", "http://10.144.144.100:9777")
        job_id = self.store.enqueue("all", node="mac")
        worker = DeliveryWorker(
            self.store, deliver_fn=lambda *a: False, max_attempts=99, start_worker=False,
            retry_backoff=True,
        )
        self.assertEqual(worker.sweep(), 0)
        self.assertEqual(self.store.get_job(job_id)["delivery_attempts"], 1)
        # Second sweep right away: the 30s first-retry delay holds it back.
        self.assertEqual(worker.sweep(), 0)
        self.assertEqual(self.store.get_job(job_id)["delivery_attempts"], 1)
        # Once the retry delay has elapsed the push is attempted again.
        last = (datetime.now() - timedelta(seconds=31)).strftime("%Y-%m-%dT%H:%M:%S")
        with self.store.connect() as db:
            db.execute(
                "UPDATE dispatch_jobs SET last_delivery_at=? WHERE id=?", (last, job_id)
            )
        self.assertEqual(worker.sweep(), 0)
        self.assertEqual(self.store.get_job(job_id)["delivery_attempts"], 2)

    def test_sweep_reaps_stale_before_delivery(self):
        job_id = self.store.enqueue("all", node="mac")
        self.store.mark_delivered(job_id)
        old = (datetime.now() - timedelta(seconds=99999)).strftime("%Y-%m-%dT%H:%M:%S")
        with self.store.connect() as db:
            db.execute("UPDATE dispatch_jobs SET started_at=? WHERE id=?", (old, job_id))
        worker = DeliveryWorker(self.store, deliver_fn=lambda *a: True, start_worker=False)
        worker.sweep()
        self.assertEqual(self.store.get_job(job_id)["status"], "failed")

    def test_idle_sweep_makes_no_delivery_calls(self):
        # The no-polling contract: with an empty queue the sweeper must not
        # touch any node agent at all.
        self.store.add_node("mac", "http://10.144.144.100:9777")
        calls = []

        def fake_deliver(*a):
            calls.append(a)
            return True

        worker = DeliveryWorker(self.store, deliver_fn=fake_deliver, start_worker=False)
        self.assertEqual(worker.sweep(), 0)
        self.assertEqual(calls, [])

    def test_delivery_worker_wakes_immediately_on_enqueue(self):
        delivered = threading.Event()
        self.store.add_node("mac", "http://10.144.144.100:9777")

        def fake_deliver(job, node, timeout_s):
            delivered.set()
            return True

        worker = DeliveryWorker(
            self.store, deliver_fn=fake_deliver, interval_s=60.0,
            start_worker=True, auto_wake=True,
        )
        try:
            # Same wiring make_delivery_worker() sets up in production.
            self.store.on_enqueue = worker.wake
            self.store.enqueue("site", site_names=["快速直推"], node="mac")
            # Should deliver in milliseconds instead of waiting 60s
            self.assertTrue(delivered.wait(timeout=2.0), "Worker did not wake up promptly on enqueue")
        finally:
            worker.stop()
            # Join the daemon before tearDown drops the temp dir: a sweep in
            # flight can still open the SQLite handle and recreate WAL files,
            # which makes shutil.rmtree fail with "Directory not empty".
            if worker._thread is not None:
                worker._thread.join(timeout=5.0)

    def test_make_delivery_worker_wires_enqueue_wake_by_default(self):
        from checkin_core.dispatch import make_delivery_worker

        worker = make_delivery_worker(self.store)
        try:
            self.assertTrue(worker.auto_wake)
            self.assertIsNotNone(self.store.on_enqueue, "default must wake the sweeper on enqueue")
        finally:
            worker.stop()
            if worker._thread is not None:
                worker._thread.join(timeout=5.0)

    def test_make_delivery_worker_auto_wake_disabled_leaves_enqueue_quiet(self):
        from checkin_core.dispatch import make_delivery_worker

        worker = make_delivery_worker(self.store, auto_wake=False)
        try:
            self.assertFalse(worker.auto_wake)
            self.assertIsNone(self.store.on_enqueue, "auto_wake=False must not wire a wake-up")
        finally:
            worker.stop()
            if worker._thread is not None:
                worker._thread.join(timeout=5.0)


class DispatchConfigTests(unittest.TestCase):
    def test_dispatch_mode_defaults_to_local(self):
        original = os.environ.pop("DAILY_CHECKIN_DISPATCH_MODE", None)
        try:
            self.assertEqual(dispatch_mode(), "local")
            os.environ["DAILY_CHECKIN_DISPATCH_MODE"] = "remote"
            self.assertEqual(dispatch_mode(), "remote")
            os.environ["DAILY_CHECKIN_DISPATCH_MODE"] = "typo"
            self.assertEqual(dispatch_mode(), "local")
        finally:
            if original is not None:
                os.environ["DAILY_CHECKIN_DISPATCH_MODE"] = original
            else:
                os.environ.pop("DAILY_CHECKIN_DISPATCH_MODE", None)

    def test_dispatch_db_path_env_and_store_sibling(self):
        original = os.environ.pop("DAILY_CHECKIN_DISPATCH_DB", None)
        try:
            self.assertEqual(
                dispatch_db_path(Path("/tmp/x/system.db")), Path("/tmp/x/dispatch.db")
            )
            os.environ["DAILY_CHECKIN_DISPATCH_DB"] = "/tmp/custom/dispatch.db"
            self.assertEqual(dispatch_db_path(), Path("/tmp/custom/dispatch.db"))
        finally:
            if original is not None:
                os.environ["DAILY_CHECKIN_DISPATCH_DB"] = original
            else:
                os.environ.pop("DAILY_CHECKIN_DISPATCH_DB", None)


class SiteNodeRoutingTests(unittest.TestCase):
    """多节点路由（2026-11-06 Windows 接入）：站点→节点映射与按节点分组派发。"""

    def setUp(self):
        self.td = TemporaryDirectory()
        self.store = DispatchStore(Path(self.td.name) / "dispatch.db")
        self.store.add_node("mac", "http://127.0.0.1:19777")
        self.store.add_node("win", "http://127.0.0.1:19778")

    def tearDown(self):
        self.td.cleanup()

    def test_set_get_and_unset_site_node(self):
        self.assertIsNone(self.store.node_for_site("hiyo"))
        self.store.set_site_node("hiyo", "win")
        self.assertEqual(self.store.node_for_site("hiyo"), "win")
        # Re-assign overwrites.
        self.store.set_site_node("hiyo", "mac")
        self.assertEqual(self.store.node_for_site("hiyo"), "mac")
        # Empty node removes the pin -> falls back to default.
        self.store.set_site_node("hiyo", "")
        self.assertIsNone(self.store.node_for_site("hiyo"))
        with self.assertRaises(ValueError):
            self.store.set_site_node("", "win")

    def test_resolve_groups_unassigned_sites_to_default_node(self):
        groups = self.store.resolve_nodes_for_sites(["A", "B"])
        self.assertEqual(groups, {"mac": ["A", "B"]})

    def test_resolve_groups_pinned_sites_by_node_preserving_order(self):
        self.store.set_site_node("hiyo", "win")
        self.store.set_site_node("relayfor", "win")
        groups = self.store.resolve_nodes_for_sites(["伏枥", "hiyo", "A", "relayfor", "hiyo"])
        # First-seen group order preserved; per-group site order preserved.
        self.assertEqual(list(groups.keys()), ["mac", "win"])
        self.assertEqual(groups["mac"], ["伏枥", "A"])
        self.assertEqual(groups["win"], ["hiyo", "relayfor", "hiyo"])

    def test_resolve_empty_sites_yields_no_groups(self):
        self.assertEqual(self.store.resolve_nodes_for_sites([]), {})

    def test_cli_assign_site_and_list(self):
        env = dict(os.environ)
        self.db_path = Path(self.td.name) / "cli.db"
        env["DAILY_CHECKIN_DISPATCH_DB"] = str(self.db_path)
        store = DispatchStore(self.db_path)
        store.add_node("win", "http://x:1")
        for args in (["assign-site", "hiyo", "win"], ["assign-site", "relayfor", "win"]):
            proc = subprocess.run(
                [sys.executable, "-m", "checkin_core.dispatch", *args],
                cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
        listing = subprocess.run(
            [sys.executable, "-m", "checkin_core.dispatch", "list-sites"],
            cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=60,
        )
        self.assertIn("hiyo\twin", listing.stdout)
        self.assertIn("relayfor\twin", listing.stdout)
        # CLI prints the resolved DB path (游离库 pitfall guard).
        self.assertIn("dispatch db:", listing.stdout)
        unassign = subprocess.run(
            [sys.executable, "-m", "checkin_core.dispatch", "unassign-site", "relayfor"],
            cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(unassign.returncode, 0, unassign.stderr)
        self.assertEqual(store.node_for_site("relayfor"), None)


class DeliverHttpTests(unittest.TestCase):
    """DeliveryWorker._deliver_http against a real local HTTP server."""

    def setUp(self):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        self.received: list[dict] = []
        self.status_map: dict[str, int] = {}
        self.td = TemporaryDirectory()
        self.store = DispatchStore(Path(self.td.name) / "dispatch.db")
        panel = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                panel.received.append({
                    "path": self.path,
                    "token": self.headers.get("X-Node-Token"),
                    "body": json.loads(self.rfile.read(length) or b"{}"),
                })
                status = panel.status_map.get(self.path, 202)
                self.send_response(status)
                self.send_header("Content-Length", "0")
                self.end_headers()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(3)
        self.td.cleanup()

    def _node(self, base_url: str | None) -> dict:
        return {"name": "mac", "base_url": base_url, "token": "tok-1"}

    def _job(self) -> dict:
        job_id = self.store.enqueue("site", site_names=["伏枥"], node="mac")
        return self.store.get_job(job_id)

    def _worker(self) -> DeliveryWorker:
        return DeliveryWorker(self.store, start_worker=False)

    def test_deliver_http_accepts_202_with_token_and_payload(self):
        worker = self._worker()
        ok, reason = worker._deliver_http(self._job(), self._node(f"http://127.0.0.1:{self.server.server_port}"), 5.0)
        self.assertTrue(ok)
        self.assertEqual(reason, "")
        self.assertEqual(len(self.received), 1)
        req = self.received[0]
        self.assertEqual(req["path"], "/dispatch")
        self.assertEqual(req["token"], "tok-1")
        self.assertEqual(req["body"]["kind"], "site")
        self.assertEqual(req["body"]["sites"], ["伏枥"])
        self.assertEqual(req["body"]["node"], "mac")

    def test_deliver_http_503_busy_is_retry_not_crash(self):
        self.status_map["/dispatch"] = 503
        worker = self._worker()
        ok, reason = worker._deliver_http(self._job(), self._node(f"http://127.0.0.1:{self.server.server_port}"), 5.0)
        self.assertFalse(ok)
        self.assertIn("503", reason)

    def test_deliver_http_unreachable_returns_false(self):
        worker = self._worker()
        # Port is free (nothing listening) → connection refused/timeout → False.
        ok, reason = worker._deliver_http(self._job(), self._node("http://127.0.0.1:1"), 1.0)
        self.assertFalse(ok)
        self.assertTrue(reason, "unreachable delivery must carry a failure hint")

    def test_deliver_http_empty_base_url_is_false(self):
        worker = self._worker()
        ok, reason = worker._deliver_http(self._job(), self._node(""), 1.0)
        self.assertFalse(ok)
        self.assertIn("base_url", reason)


class DispatchCliTests(unittest.TestCase):
    """`python -m checkin_core.dispatch` operator CLI on the panel host."""

    def setUp(self):
        self.td = TemporaryDirectory()
        self.db = Path(self.td.name) / "dispatch.db"
        self.env = dict(os.environ)
        self.env["DAILY_CHECKIN_DISPATCH_DB"] = str(self.db)

    def tearDown(self):
        self.td.cleanup()

    def _run(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "checkin_core.dispatch", *args],
            cwd=str(ROOT), env=self.env, capture_output=True, text=True, timeout=60,
        )

    def test_add_node_prints_token_once_and_list_hides_it(self):
        proc = self._run("add-node", "mac", "http://10.144.144.100:9777")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        token_line = [ln for ln in proc.stdout.splitlines() if ln.startswith("node token")]
        self.assertEqual(len(token_line), 1)
        token = token_line[0].rsplit(" ", 1)[-1]
        listing = self._run("list-nodes")
        self.assertIn("mac", listing.stdout)
        self.assertIn("http://10.144.144.100:9777", listing.stdout)
        self.assertNotIn(token, listing.stdout)
        # Duplicate registration rejected.
        dup = self._run("add-node", "mac", "http://other:1")
        self.assertNotEqual(dup.returncode, 0)

    def test_jobs_listing_shows_dispatch_rows(self):
        store = DispatchStore(self.db)
        store.add_node("mac", "http://x:9777")
        job_id = store.enqueue("site", site_names=["伏枥"])
        store.mark_delivered(job_id)
        store.finish(job_id, "mac", "done", 0, "[伏枥] ALREADY")
        proc = self._run("jobs")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("#1", proc.stdout)
        self.assertIn("done", proc.stdout)
        self.assertIn("伏枥", proc.stdout)

    def test_remove_node(self):
        self._run("add-node", "tmp-node", "http://x:1")
        proc = self._run("remove-node", "tmp-node")
        self.assertEqual(proc.returncode, 0)
        self.assertIn("removed", proc.stdout)


class SyncScriptGuardTests(unittest.TestCase):
    """scripts/sync-db-to-panel-mac.sh guard paths (no network involved)."""

    def test_missing_db_env_exits_zero_silently(self):
        if sys.platform == "win32":
            # The script is POSIX/zsh; on Windows runners only the guard
            # contract matters, which the source assertions below pin.
            self.skipTest("zsh script is POSIX-only; guard covered by source assertions")
        env = dict(os.environ)
        env.pop("DAILY_CHECKIN_DB", None)
        proc = subprocess.run(
            ["/bin/zsh", str(ROOT / "scripts" / "sync-db-to-panel-mac.sh")],
            env=env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertIn("skip", proc.stderr)

    def test_launch_agent_script_sources_env_and_execs_agent(self):
        text = (ROOT / "scripts" / "launch-dispatch-agent.sh").read_text(encoding="utf-8")
        self.assertIn("dispatch agent", text.splitlines()[1])
        self.assertIn("daily-checkin-staging/env.sh", text)
        self.assertIn("-m checkin_core.dispatch_agent", text)
        self.assertIn("exec", text)


class AgentLifecycleGuardTests(unittest.TestCase):
    """Single-instance lock + stale-tunnel sweep (2026-11-09 win outage)."""

    def test_tunnel_specs_match_ssh_forwarding_shapes(self):
        from checkin_core.dispatch_agent import (
            forward_tunnel_spec, reverse_tunnel_spec,
        )

        self.assertEqual(
            reverse_tunnel_spec(19778, 9777), "127.0.0.1:19778:127.0.0.1:9777"
        )
        self.assertEqual(
            forward_tunnel_spec(19780), "127.0.0.1:19780:127.0.0.1:8765"
        )

    def test_single_instance_lock_is_exclusive_across_processes(self):
        from checkin_core.dispatch_agent import acquire_single_instance

        with TemporaryDirectory() as tmp:
            lock = Path(tmp) / "agent.lock"
            holder_code = (
                "import sys, time\n"
                "from pathlib import Path\n"
                "from checkin_core.dispatch_agent import acquire_single_instance\n"
                "state, fh = acquire_single_instance(Path(sys.argv[1]))\n"
                "print(state, flush=True)\n"
                "time.sleep(30)\n"
            )
            env = dict(os.environ)
            env["PYTHONPATH"] = str(ROOT)
            holder = subprocess.Popen(
                [sys.executable, "-c", holder_code, str(lock)],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                self.assertEqual(holder.stdout.readline().strip(), "ok")
                state, fh = acquire_single_instance(lock)
                self.assertEqual(state, "busy")
                self.assertIsNone(fh)
            finally:
                holder.terminate()
                try:
                    holder.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    holder.kill()
            state, fh = acquire_single_instance(lock)
            self.assertEqual(state, "ok")
            fh.close()

    def test_kill_stale_tunnels_ignores_unrelated_spec(self):
        from checkin_core.dispatch_agent import kill_stale_tunnels

        # A spec nobody forwards -> zero kills (pkill exits 1 / PS prints none).
        self.assertEqual(kill_stale_tunnels(["127.0.0.1:59999:127.0.0.1:59998"]), 0)

    def test_serve_forever_acquires_lock_and_sweeps_before_tunnels(self):
        text = (ROOT / "checkin_core" / "dispatch_agent.py").read_text(encoding="utf-8")
        body = text.split("def serve_forever(self)", 1)[1].split("def main()", 1)[0]
        self.assertIn("acquire_single_instance(_agent_lock_path())", body)
        self.assertIn("kill_stale_tunnels(specs)", body)
        self.assertLess(
            body.index("kill_stale_tunnels(specs)"),
            body.index("_tunnel_loop"),
            "stale tunnels must be swept before new tunnel threads start",
        )

    def test_watchdog_supervises_agent_not_local_ui(self):
        text = (ROOT / "scripts" / "watchdog-bg.pyw").read_text(encoding="utf-8")
        self.assertIn('start-dispatch-agent-win-hidden.vbs', text)
        self.assertIn('checkin_core.dispatch_agent', text)
        self.assertNotIn('launch-bg.pyw', text)
        self.assertNotIn('("api", 8765)', text)


if __name__ == "__main__":
    unittest.main()
