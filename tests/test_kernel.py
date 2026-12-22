#!/usr/bin/env python3
"""The job kernel: store, dependency walk, admission, recovery, locks, executor, tick.
No network, GPU or YouTube is used."""

import ast
import io
import os
import signal
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

SRC = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC))

from tellio.kernel import clock, dispatcher, executor, resources  # noqa: E402
from tellio.kernel.admit import admit  # noqa: E402
from tellio.kernel.job import Cooldown, Done, Fatal, Retry  # noqa: E402
from tellio.kernel.locks import try_lock, wait_lock  # noqa: E402
from tellio.kernel.registry import HANDLERS, Handler, register  # noqa: E402
from tellio.kernel.spawn import spawn  # noqa: E402
from tellio.kernel.store import JobStore  # noqa: E402
from tellio.kernel.walk import candidates  # noqa: E402

RESULTS = {}


@register
class Probe(Handler):
    """A test kind: returns or raises what RESULTS holds for the job."""
    kind = "test_kind"

    def can_start(self, job):
        return job.payload.get("not_yet")

    def run(self, job, ctx):
        ctx.save(step="started")
        result = RESULTS.get(job.id, Done())
        if isinstance(result, BaseException):
            raise result
        return result


@register
class OtherProbe(Probe):
    kind = "other_kind"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = JobStore(self.root / "jobs.sqlite3")
        self.addCleanup(self.store.close)
        self.kinds = {"test_kind": {"max_concurrent": 5, "retry_after_min": 30}}
        RESULTS.clear()

    def add(self, **kw):
        kw.setdefault("payload", {})
        return self.store.add("test_kind", kw.pop("payload"), **kw)[0]

    def raw(self, sql, *args):
        self.store.db.execute(sql, args)

    def walk(self, at=None):
        return [job.id for job in candidates(self.store, at or time.time())]

    def done(self, *ids):
        for job in ids:
            self.store.claim(job)
            self.store.finish(job, Done())


class StoreTests(Base):
    def test_claim_is_once_and_counts_attempts(self):
        job = self.add()
        self.assertTrue(self.store.claim(job))
        self.assertFalse(self.store.claim(job), "a second claim of a running job must fail")
        got = self.store.get(job)
        self.assertEqual((got.status, got.attempts), ("running", 1))

    def test_key_makes_add_idempotent(self):
        first = self.store.add("test_kind", {}, key="k")
        self.assertEqual(self.store.add("test_kind", {"other": 1}, key="k"), (first[0], False))
        self.assertEqual(len(self.store.all()), 1)

    def test_add_rejects_missing_dependency_bad_payload_and_running(self):
        with self.assertRaisesRegex(ValueError, "do not exist"):
            self.add(depends_on=[99])
        with self.assertRaises(ValueError):
            self.store.add("test_kind", ["not", "an", "object"])
        with self.assertRaises(ValueError):
            self.add(status="running")
        self.assertEqual(self.store.all(), {})

    def test_outcomes(self):
        ids = [self.add() for _ in range(4)]
        for job_id, outcome in zip(ids, [Done(), Retry(500, "net"), Cooldown(900, "quota"), Fatal("bad")]):
            self.store.claim(job_id)
            self.store.block(job_id, "old reason")
            self.store.finish(job_id, outcome)
        jobs = [self.store.get(i) for i in ids]
        self.assertEqual([j.status for j in jobs], ["done", "pending", "pending", "failed"])
        self.assertEqual([j.run_after for j in jobs], [0, 500, 900, 0])
        self.assertEqual([j.last_error for j in jobs], [None, "retry: net", "cooldown: quota", "fatal: bad"])
        self.assertTrue(all(j.blocked_reason is None and j.pid is None for j in jobs))
        with self.assertRaises(TypeError):
            self.store.finish(ids[0], "done")

    def test_cooldown_is_derived_from_pending_cooldowns_only(self):
        a, b, c = self.add(), self.add(), self.add()
        for job_id, outcome in ((a, Cooldown(900, "q")), (b, Retry(5000, "net")), (c, Cooldown(7000, "q"))):
            self.store.claim(job_id)
            self.store.finish(job_id, outcome)
        self.assertEqual(self.store.cooldown_until("test_kind"), 7000)
        self.store.retry(c)                       # a person cleared it: no longer a cooldown
        self.assertEqual(self.store.cooldown_until("test_kind"), 900)
        self.assertEqual(self.store.cooldown_until("other_kind"), 0)

    def test_retry_only_failed_or_pending(self):
        job = self.add()
        self.store.claim(job)
        with self.assertRaisesRegex(ValueError, "running"):
            self.store.retry(job)
        self.store.finish(job, Fatal("bad"))
        self.store.retry(job)
        got = self.store.get(job)
        self.assertEqual((got.status, got.run_after), ("pending", 0))
        self.assertIn("fatal: bad", got.last_error)
        with self.assertRaises(ValueError):
            self.store.retry(999)

    def test_database_is_private(self):
        self.assertEqual((self.root / "jobs.sqlite3").stat().st_mode & 0o777, 0o600)

    def test_retry_does_not_reset_a_concurrently_claimed_job(self):
        job_id = self.add()
        pending = self.store.get(job_id)
        self.assertTrue(self.store.claim(job_id))
        with patch.object(self.store, "get", return_value=pending):
            with self.assertRaises(ValueError):
                self.store.retry(job_id)
        self.assertEqual(self.store.get(job_id).status, "running")


class WalkTests(Base):
    def test_priority_then_id(self):
        a, b, c = self.add(), self.add(priority=5), self.add()
        self.assertEqual(self.walk(), [b, a, c])

    def test_done_dependency_goes_before_a_new_job(self):
        first = self.add()
        new = self.add()
        after_first = self.add(depends_on=[first])
        self.assertEqual(self.walk(), [first, new])
        self.done(first)
        self.assertEqual(self.walk(), [after_first, new])  # the chain goes on before job `new` starts

    def test_priority_beats_a_done_dependency(self):
        first = self.add(priority=0)
        after_first = self.add(depends_on=[first], priority=0)
        urgent = self.add()
        self.done(first)
        self.assertEqual(self.store.get(urgent).priority, 1)
        self.assertEqual(self.walk(), [urgent, after_first])

    def test_a_job_takes_the_priority_of_jobs_waiting_on_it(self):
        other = self.add()
        one = self.add()
        two = self.add(depends_on=[one])
        self.add(depends_on=[two], priority=9)
        self.assertEqual(self.walk(), [one, other])
        self.done(one)
        self.assertEqual(self.walk(), [two, other])

    def test_running_dependency_waits_without_a_reason(self):
        one = self.add()
        two = self.add(depends_on=[one])
        self.raw("UPDATE jobs SET blocked_reason='old reason' WHERE id=?", two)
        self.store.claim(one)
        self.assertEqual(self.walk(), [])
        self.assertIsNone(self.store.get(two).blocked_reason)  # an old reason is cleared

    def test_failed_dependency_blocks_with_reason(self):
        one = self.add()
        two = self.add(depends_on=[one])
        three = self.add(depends_on=[two])
        self.store.claim(one)
        self.store.finish(one, Fatal("x"))
        self.assertEqual(self.walk(), [])
        self.assertEqual(self.store.get(two).blocked_reason, f"waiting on job {one} (failed)")
        self.assertEqual(self.store.get(three).blocked_reason, f"waiting on job {one} (failed)")

    def test_missing_dependency_and_cycle(self):
        a, b = self.add(), self.add()
        self.raw("UPDATE jobs SET depends_on='[77]' WHERE id=?", a)
        self.raw("UPDATE jobs SET depends_on=? WHERE id=?", f"[{b}]", b)
        self.assertEqual(self.walk(), [])
        self.assertIn("job 77, which does not exist", self.store.get(a).blocked_reason)
        self.assertEqual(self.store.get(b).blocked_reason, "dependency cycle")

    def test_longer_cycle(self):
        a = self.add()
        b = self.add(depends_on=[a])
        self.raw("UPDATE jobs SET depends_on=? WHERE id=?", f"[{b}]", a)
        self.assertEqual(self.walk(), [])
        self.assertEqual(self.store.get(a).blocked_reason, "dependency cycle")
        self.assertEqual(self.store.get(b).blocked_reason, "dependency cycle")

    def test_job_waiting_for_its_retry_time(self):
        one = self.add()
        two = self.add(depends_on=[one])
        self.store.claim(one)
        self.store.finish(one, Retry(time.time() + 3600, "net down"))
        self.assertEqual(self.walk(), [])
        self.assertRegex(self.store.get(one).blocked_reason, r"waits until .* UTC \(retry: net down\)")
        self.assertIsNone(self.store.get(two).blocked_reason)
        self.assertEqual(self.walk(time.time() + 7200), [one])

    def test_all_dependencies_must_be_done(self):
        a, b = self.add(), self.add()
        c = self.add(depends_on=[a, b], priority=1)
        self.done(a)
        self.assertEqual(self.walk(), [b])  # b has c's priority
        self.done(b)
        self.assertEqual(self.walk(), [c])


class AdmitTests(Base):
    def handler(self, **cfg):
        return HANDLERS["test_kind"]({"max_concurrent": 2, **cfg})

    def check(self, handler, payload=None, **kw):
        job = self.store.get(self.add(payload=payload or {}))
        args = dict(free={"vram_gb": 8}, started=set(), running=0, cooldown_until=0, at=100) | kw
        return admit(handler, job, **args)

    def test_rules(self):
        self.assertIsNone(self.check(self.handler(peak={"vram_gb": 4})))
        self.assertIn("disabled", self.check(self.handler(enabled=False)))
        self.assertIn("cap 2", self.check(self.handler(), running=2))
        self.assertIn("cooling down", self.check(self.handler(), cooldown_until=101))
        self.assertIsNone(self.check(self.handler(), cooldown_until=100))
        self.assertIn("one start per tick", self.check(self.handler(peak={"vram_gb": 4}), started={"vram_gb"}))
        self.assertIn("unknown", self.check(self.handler(peak={"disk_gb": 1})))
        self.assertIn("free 8.0 < peak 9", self.check(self.handler(peak={"vram_gb": 9})))
        self.assertEqual(self.check(self.handler(), {"not_yet": "own check"}), "own check")


class Fixed(resources.Probe):
    def __init__(self, values=None, error=None):
        self.values, self.error = values or {}, error

    def read(self):
        if self.error:
            raise self.error
        return self.values


class ResourceTests(unittest.TestCase):
    def test_failing_probe_is_unknown(self):
        free, unknown = resources.read_all([Fixed({"a": 1}), Fixed(error=ConnectionError("off"))])
        self.assertEqual(free, {"a": 1})
        self.assertEqual(len(unknown), 1)

    def test_from_config(self):
        probes = resources.from_config(["cpu", "disk:/", "gpu_ssh", "flow_browser"])
        self.assertEqual([type(p).__name__ for p in probes], ["Cpu", "Disk", "GpuSsh", "FlowBrowser"])
        free, _ = resources.read_all(probes[:2])
        self.assertGreaterEqual(free["cpu"], 0)
        self.assertGreater(free["disk_gb"], 0)
        with self.assertRaises(ValueError):
            resources.from_config(["ram"])

    def test_flow_browser_probe_reads_the_worker_lock(self):
        from tellio.adapters import flow_browser
        with tempfile.TemporaryDirectory() as folder, patch.object(flow_browser, "TRANSFER", Path(folder)):
            self.assertEqual(resources.FlowBrowser().read(), {"flow_browser": 1.0})
            fd = try_lock(Path(folder) / "worker.lock")
            self.assertEqual(resources.FlowBrowser().read(), {"flow_browser": 0.0})
            os.close(fd)
            self.assertEqual(resources.FlowBrowser().read(), {"flow_browser": 1.0})

    def test_clock_shift(self):
        os.environ["TELLIO_CLOCK_SHIFT"] = "7200"
        try:
            self.assertAlmostEqual(clock.now() - time.time(), 7200, delta=5)
        finally:
            del os.environ["TELLIO_CLOCK_SHIFT"]


class TickTests(Base):
    def setUp(self):
        super().setUp()
        self.spawned = []
        self.locks = self.root / "locks"

    def spawner(self, job_id, fd, log_dir, database=None):
        self.spawned.append(job_id)
        os.close(fd)
        return 4242

    def tick(self, probes=(), **kw):
        return dispatcher.tick(self.store, kw.pop("kinds", self.kinds), list(probes), lock_dir=self.locks,
                               log_dir=self.root / "logs", dispatch_lock=self.root / "dispatch.lock",
                               spawner=kw.pop("spawner", self.spawner), wait=kw.pop("wait", 0),
                               only=kw.pop("only", None), dry_run=kw.pop("dry_run", False), **kw)

    def test_starts_each_job_once_per_tick(self):
        one = self.add()
        self.add(depends_on=[one], priority=3)
        self.add(depends_on=[one], priority=2)        # two chains end on the same job
        self.assertEqual(self.tick(), [one])
        got = self.store.get(one)
        self.assertEqual((got.status, got.pid, got.attempts), ("running", 4242, 1))

    def test_one_start_per_resource_per_tick(self):
        kinds = {"test_kind": {"max_concurrent": 5, "peak": {"vram_gb": 1}}}
        a, b = self.add(), self.add()
        self.assertEqual(self.tick([Fixed({"vram_gb": 10})], kinds=kinds), [a])
        self.assertIn("one start per tick", self.store.get(b).blocked_reason)

    def test_shared_flow_cap_counts_running_jobs_of_other_kinds_before_browser_lock(self):
        kinds = {kind: {"max_concurrent": 3, "peak": {"flow_browser": 1}} for kind in ("test_kind", "other_kind")}
        first = self.add()
        second = self.store.add("other_kind", {})[0]
        self.store.claim(first)
        self.locks.mkdir()
        held = try_lock(self.locks / f"{first}.lock")
        try:
            self.assertEqual(self.tick([Fixed({"flow_browser": 1})], kinds=kinds, only={"other_kind"},
                                       shared_caps={"flow_browser": 1}), [])
            self.assertIn("shared cap 1", self.store.get(second).blocked_reason)
        finally:
            os.close(held)

    def test_shared_voice_cap_is_combined_and_remaining_resources_are_checked(self):
        kinds = {kind: {"max_concurrent": 3, "shared_groups": ["voice_render"], "peak": {"vram_gb": 4}}
                 for kind in ("test_kind", "other_kind")}
        running = [self.add(), self.store.add("other_kind", {})[0]]
        third = self.add()
        fourth = self.store.add("other_kind", {})[0]
        self.locks.mkdir()
        held = []
        for job_id in running:
            self.store.claim(job_id)
            held.append(try_lock(self.locks / f"{job_id}.lock"))
        try:
            self.assertEqual(self.tick([Fixed({"vram_gb": 2})], kinds=kinds, shared_caps={"voice_render": 3}), [])
            self.assertIn("free 2.0 < peak 4", self.store.get(third).blocked_reason)
            self.assertEqual(self.tick([Fixed({"vram_gb": 10})], kinds=kinds, shared_caps={"voice_render": 3}), [third])
            self.assertIn("shared cap 3", self.store.get(fourth).blocked_reason)
        finally:
            for fd in held:
                os.close(fd)

    def test_unknown_resource_waits(self):
        kinds = {"test_kind": {"peak": {"vram_gb": 1}}}
        a = self.add()
        self.assertEqual(self.tick([Fixed(error=OSError("PC off"))], kinds=kinds), [])
        self.assertEqual(self.store.get(a).blocked_reason, "vram_gb: unknown")

    def test_cap_counts_running_jobs(self):
        kinds = {"test_kind": {"max_concurrent": 2}}
        ids = [self.add() for _ in range(3)]
        holders = []
        for job_id in ids[:2]:                        # two live executors hold their locks
            self.store.claim(job_id)
            self.locks.mkdir(exist_ok=True)
            holders.append(try_lock(self.locks / f"{job_id}.lock"))
        try:
            self.assertEqual(self.tick(kinds=kinds), [])
            self.assertIn("2 running, cap 2", self.store.get(ids[2]).blocked_reason)
        finally:
            for fd in holders:
                os.close(fd)

    def test_unconfigured_kind_is_skipped(self):
        job = self.store.add("no_such_kind", {})[0]
        self.assertEqual(self.tick(), [])
        self.assertIn("not configured", self.store.get(job).blocked_reason)

    def test_second_tick_while_first_runs_does_nothing(self):
        self.add()
        held = try_lock(self.root / "dispatch.lock")
        try:
            self.assertEqual(self.tick(), [])
        finally:
            os.close(held)

    def test_tick_after_done_waits_for_the_shared_lock(self):
        job = self.add()
        held = try_lock(self.root / "dispatch.lock")
        threading.Timer(0.5, os.close, [held]).start()   # a cron tick ends half a second later
        self.assertEqual(self.tick(wait=5), [job])

    def test_wait_lock_gives_up_after_its_timeout(self):
        held = try_lock(self.root / "dispatch.lock")
        try:
            clock = iter([0, 0.5, 1.5, 2.5])
            naps = []
            self.assertIsNone(wait_lock(self.root / "dispatch.lock", 2, sleep=naps.append, clock=lambda: next(clock)))
            self.assertEqual(naps, [1, 1])
        finally:
            os.close(held)

    def test_only_starts_the_kinds_asked_for(self):
        kinds = {**self.kinds, "other_kind": {"max_concurrent": 5}}
        other = self.store.add("other_kind", {})[0]
        self.raw("UPDATE jobs SET blocked_reason='old reason' WHERE id=?", other)
        mine = self.add()
        self.assertEqual(self.tick(kinds=kinds, only={"test_kind"}), [mine])
        self.assertEqual(self.store.get(other).status, "pending")
        self.assertEqual(self.store.get(other).blocked_reason, "old reason")    # left as it was

    def test_only_still_needs_a_dependency_of_another_kind_done(self):
        kinds = {**self.kinds, "other_kind": {"max_concurrent": 5}}
        first = self.store.add("other_kind", {})[0]
        then = self.add(depends_on=[first], priority=5)
        self.assertEqual(self.tick(kinds=kinds, only={"test_kind"}), [])
        self.done(first)
        self.assertEqual(self.tick(kinds=kinds, only={"test_kind"}), [then])

    def test_dry_run_changes_nothing(self):
        kinds = {"test_kind": {"max_concurrent": 5, "peak": {"vram_gb": 1}}}
        a, b = self.add(), self.add()
        failed = self.add()
        self.store.claim(failed)
        self.store.finish(failed, Fatal("broken"))
        stuck = self.add(depends_on=[failed])
        dead = self.add()
        self.store.claim(dead)                        # running, but no executor holds its lock
        before = {j.id: (j.status, j.blocked_reason, j.attempts) for j in self.store.all().values()}
        held = try_lock(self.root / "dispatch.lock")  # a dry run does not need the tick lock
        out = io.StringIO()
        try:
            with redirect_stdout(out):
                self.assertEqual(self.tick([Fixed({"vram_gb": 10})], kinds=kinds, dry_run=True), [a])
        finally:
            os.close(held)
        self.assertEqual(self.spawned, [])
        self.assertEqual({j.id: (j.status, j.blocked_reason, j.attempts) for j in self.store.all().values()}, before)
        text = out.getvalue()
        for line in (f"would recover: job {dead}", f"would start job {a} test_kind",
                     f"would wait job {b}: vram_gb: one start per tick", f"would wait job {stuck}: waiting on job {failed}",
                     "would start 1 job(s)"):
            self.assertIn(line, text)

    def test_dry_run_counts_its_own_starts_against_the_cap(self):
        kinds = {"test_kind": {"max_concurrent": 1}}
        a, b = self.add(), self.add()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(self.tick(kinds=kinds, dry_run=True), [a])
        self.assertIsNone(self.store.get(b).blocked_reason)

    def test_cli_kind_flag(self):
        from tellio import cli
        calls = []
        with patch.object(cli, "_kinds", lambda: ([], {"test_kind": {}, "other_kind": {}}, {"voice_render": 3})), \
                patch("tellio.kernel.dispatcher.tick", lambda *a, **kw: calls.append(kw)):
            cli._dispatch(self.store, only=["test_kind,other_kind", "test_kind"], dry_run=True)
            with self.assertRaisesRegex(ValueError, "unknown kind nope"):
                cli._dispatch(self.store, only=["nope"])
        self.assertEqual(calls, [{"wait": 0, "only": {"test_kind", "other_kind"}, "dry_run": True, "shared_caps": {"voice_render": 3}}])

    def test_spawn_failure_requeues(self):
        job = self.add()

        def broken(job_id, fd, log_dir, database=None):
            os.close(fd)
            raise OSError("no python")
        self.assertEqual(self.tick(spawner=broken), [])
        got = self.store.get(job)
        self.assertEqual(got.status, "pending")
        self.assertIn("spawn failed", got.last_error)

    def test_recover_requeues_dead_and_keeps_live(self):
        dead, live = self.add(), self.add()
        self.store.claim(dead)
        self.store.claim(live)
        self.locks.mkdir()
        held = try_lock(self.locks / f"{live}.lock")
        try:
            self.assertEqual(dispatcher.recover(self.store, self.locks), [dead])
        finally:
            os.close(held)
        self.assertEqual(self.store.get(dead).status, "pending")
        self.assertEqual(self.store.get(dead).last_error, "executor died")
        self.assertEqual(self.store.get(live).status, "running")

    def test_cooldown_blocks_whole_kind(self):
        a, b = self.add(), self.add()
        self.store.claim(a)
        self.store.finish(a, Cooldown(time.time() + 3600, "quota"))
        self.assertEqual(self.tick(), [])
        self.assertIn("cooling down", self.store.get(b).blocked_reason)


class ExecutorTests(Base):
    def run_job(self, result, kinds=None):
        job = self.add()
        RESULTS[job] = result
        self.store.claim(job)
        executor.execute(self.store, kinds or self.kinds, job)
        return self.store.get(job)

    def test_done_saves_checkpoint(self):
        got = self.run_job(Done())
        self.assertEqual((got.status, got.checkpoint), ("done", {"step": "started"}))

    def test_exception_and_exit_retry_after_configured_minutes(self):
        for error in (RuntimeError("boom"), SystemExit("script stopped")):
            before = time.time()
            got = self.run_job(error)
            self.assertEqual(got.status, "pending")
            self.assertAlmostEqual(got.run_after - before, 30 * 60, delta=5)
            self.assertIn(type(error).__name__, got.last_error)

    def test_a_run_past_its_kinds_timeout_fails_without_retry(self):
        class Stuck(Exception):
            pass

        def stuck_handler_swallowing_errors():
            try:
                time.sleep(5)
            except Exception:            # a handler's broad except must not catch the timeout
                raise Stuck
        job = self.add()
        RESULTS[job] = RuntimeError("unused")
        self.store.claim(job)
        kinds = {"test_kind": {"max_concurrent": 5, "retry_after_min": 30, "timeout_min": 0.002}}
        with patch.object(Probe, "run", lambda self, job, ctx: stuck_handler_swallowing_errors()), \
                redirect_stderr(io.StringIO()):
            started = time.monotonic()
            executor.execute(self.store, kinds, job)
        got = self.store.get(job)
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(got.status, "failed")
        self.assertIn("timed out after 0.002 min", got.last_error)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))
        self.assertEqual(self.run_job(Done()).status, "done")   # no timeout configured: unchanged

    def test_unknown_kind_is_fatal(self):
        job = self.store.add("gone_kind", {})[0]
        self.store.claim(job)
        executor.execute(self.store, self.kinds, job)
        self.assertEqual(self.store.get(job).status, "failed")

    def test_missing_job(self):
        self.assertIsNone(executor.execute(self.store, self.kinds, 999))

    def test_a_tick_runs_after_done_and_when_a_retry_is_due(self):
        ticks, due = [], []
        at = time.time() + 60
        for result in (Done(), Retry(at, "net"), Fatal("bad"), RuntimeError("boom")):
            job = self.add()
            RESULTS[job] = result
            self.store.claim(job)
            with redirect_stderr(io.StringIO()):
                executor.execute(self.store, self.kinds, job, after_done=lambda job=job: ticks.append(job),
                                 after_retry=due.append)
        self.assertEqual(len(ticks), 2)   # Done, and Fatal: a failed job frees its resource too
        # A Retry and a crash (which becomes a Retry) both ask for a tick when due.
        self.assertEqual(due[0], at)
        self.assertEqual(len(due), 2)

    def test_cli_ticks_when_a_retry_is_due_after_letting_the_job_lock_go(self):
        from tellio import cli
        log, slept, ran = self.root / "logs" / "dispatch.log", [], []
        fd = try_lock(self.root / "job.lock")
        with patch.object(cli.paths, "DISPATCH_LOG", log), \
                patch.object(cli, "_dispatch", lambda store, wait: ran.append(wait)):
            cli._tick_when_due(self.store, time.time() + 2 * 3600, fd, sleep=slept.append)
            self.assertEqual((slept, ran), ([], []))           # far off: cron's tick takes it
            cli._tick_when_due(self.store, time.time() + 60, fd, sleep=slept.append)
        self.assertAlmostEqual(slept[0], 61, delta=2)
        self.assertEqual(ran, [60])
        self.assertIn("after a retry is due:", log.read_text(encoding="utf-8"))
        other = try_lock(self.root / "job.lock")               # the job lock was let go
        self.assertIsNotNone(other)
        os.close(other)

    def test_a_failing_tick_does_not_undo_done(self):
        job = self.add()
        RESULTS[job] = Done()
        self.store.claim(job)

        def broken():
            raise RuntimeError("tick broke")
        with redirect_stderr(io.StringIO()):
            executor.execute(self.store, self.kinds, job, after_done=broken)
        self.assertEqual(self.store.get(job).status, "done")

    def test_cli_tick_after_done_writes_to_the_dispatch_log(self):
        from tellio import cli
        log = self.root / "logs" / "dispatch.log"
        with patch.object(cli.paths, "DISPATCH_LOG", log), \
                patch.object(cli, "_dispatch", lambda store, wait: print(f"tick ran, waits {wait} s for the lock")):
            cli._tick_now(self.store)
        self.assertEqual(log.read_text(encoding="utf-8"), "after a job ends:\ntick ran, waits 60 s for the lock\n")


HOLD = """
import os, sys, time
fd = int(sys.argv[1])
os.fstat(fd)                      # the inherited lock is open here
open(sys.argv[2], "w").close()    # tell the test we are running
time.sleep(60)
"""


class LockHandoffTests(Base):
    """The real spawn: the child inherits the job lock and the parent drops its copy."""

    def test_lock_follows_executor_until_kill(self):
        job = self.add()
        self.store.claim(job)
        locks = self.root / "locks"
        locks.mkdir()
        fd = try_lock(locks / f"{job}.lock")
        ready = self.root / "ready"
        pid = spawn(job, fd, self.root / "logs", argv=[sys.executable, "-c", HOLD, str(fd), str(ready)])
        with self.assertRaises(OSError):
            os.fstat(fd)                                  # spawn closed the parent's copy
        try:
            for _ in range(100):
                if ready.exists():
                    break
                time.sleep(0.05)
            self.assertTrue(ready.exists(), "child did not start")
            self.assertEqual(dispatcher.recover(self.store, locks), [], "a live executor must keep its job")
            self.assertEqual(self.store.get(job).status, "running")
        finally:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        self.assertEqual(dispatcher.recover(self.store, locks), [job])
        self.assertEqual(self.store.get(job).status, "pending")
        self.assertTrue((self.root / "logs" / f"{job}.log").exists())


class ImportRuleTests(unittest.TestCase):
    """The microkernel's layers: kernel, kinds (plug-ins), shared (code more than one kind uses), adapters."""

    def imports(self, folder):
        found = {}
        for path in (SRC / "tellio" / folder).rglob("*.py"):
            names = set()
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.ImportFrom) and node.module:
                    names.add(node.module)
                    if node.module == "tellio" or node.module.startswith("tellio."):
                        names |= {f"{node.module}.{a.name}" for a in node.names}
                elif isinstance(node, ast.Import):
                    names |= {a.name for a in node.names}
            found[str(path.relative_to(SRC / "tellio"))] = names
        return found

    def test_kernel_knows_no_kind(self):
        for name, mods in self.imports("kernel").items():
            self.assertFalse([m for m in mods if m.startswith(("tellio.kinds", "tellio.shared"))], name)

    def test_adapters_import_only_adapters(self):
        for name, mods in self.imports("adapters").items():
            self.assertFalse([m for m in mods if m.startswith("tellio.") and not m.startswith("tellio.adapters")], name)

    def test_shared_imports_only_shared_and_adapters(self):
        for name, mods in self.imports("shared").items():
            self.assertFalse([m for m in mods if m.startswith("tellio.")
                              and not m.startswith(("tellio.shared", "tellio.adapters"))], name)

    def test_no_kind_imports_another_kind(self):
        for name, mods in self.imports("kinds").items():
            kind = name.split("/")[1]
            if kind.endswith(".py"):  # kinds/_command.py, kinds/__init__.py
                continue
            others = [m for m in mods if m.startswith("tellio.kinds.")
                      and m.split(".")[2] not in (kind, "_command")]
            self.assertFalse(others, name)

    def test_only_adapters_reach_outside(self):
        """Kinds and shared code call yt-dlp, the web, ffmpeg and other programs only through adapters/."""
        outside = ("subprocess", "requests", "urllib.request", "yt_dlp", "imageio_ffmpeg", "socket")
        for folder in ("kinds", "shared"):
            for name, mods in self.imports(folder).items():
                self.assertFalse([m for m in mods if m.startswith(outside)], f"{folder}/{name}")

    def test_adapters_hold_no_commands(self):
        """Commands (argument parsing, a main()) live in cli.py, shared/ or a kind, never in an adapter."""
        for path in (SRC / "tellio" / "adapters").glob("*.py"):
            text = path.read_text()
            self.assertNotIn("def main(", text, path.name)
            self.assertNotIn("__main__", text, path.name)
            self.assertNotIn("argparse", text, path.name)

    def test_only_these_packages(self):
        folders = sorted(p.name for p in (SRC / "tellio").iterdir() if p.is_dir() and p.name != "__pycache__")
        self.assertEqual(folders, ["adapters", "film", "kernel", "kinds", "shared"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
