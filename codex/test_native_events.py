from concurrent.futures import Future
from contextlib import closing
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from native_events import Debounce, RETRY_DELAYS, Scheduler, Watcher


class WatcherTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.codex = self.root / "codex"
        self.codex.mkdir()
        self.queue = self.root / "private" / "queue"
        self.wal = self.codex / "thread_history_1.sqlite-wal"
        self.inbox = self.queue / "queue.sqlite3"

    def expect(self, watcher, label):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            changes = watcher.wait(max(0, deadline - time.monotonic()))
            if label in changes:
                return
        self.fail(f"Did not receive a {label} event")

    def test_wal_write_replace_and_repeat(self):
        self.wal.write_bytes(b"initial")
        with Watcher({self.wal: "alerts"}) as watcher:
            for index in range(3):
                with self.wal.open("ab") as wal:
                    wal.write(bytes([index]))
                self.expect(watcher, "alerts")

            self.wal.unlink()
            self.expect(watcher, "alerts")
            self.wal.write_bytes(b"recreated")
            self.expect(watcher, "alerts")

            watcher.close_retired()
            old_fd = watcher.files[self.wal][0]
            replacement = self.wal.with_suffix(".replacement")
            replacement.write_bytes(b"new inode")
            replacement.replace(self.wal)
            self.expect(watcher, "alerts")
            self.assertIn(old_fd, watcher.retired)
            self.assertNotEqual(os.fstat(old_fd).st_ino, self.wal.stat().st_ino)
            watcher.close_retired()
            with self.assertRaises(OSError):
                os.fstat(old_fd)
            self.wal.write_bytes(b"after replace")
            self.expect(watcher, "alerts")

    def test_missing_queue_directory_and_replaced_parent(self):
        with Watcher({self.inbox: "queue"}) as watcher:
            self.queue.mkdir(parents=True)
            self.inbox.write_bytes(b"new")
            self.expect(watcher, "queue")
            self.queue.rename(self.queue.with_suffix(".previous"))
            self.queue.mkdir()
            self.inbox.write_bytes(b"replacement")
            self.expect(watcher, "queue")
            self.inbox.write_bytes(b"after replace")
            self.expect(watcher, "queue")

    def test_rollback_queue_commit_wakes_but_read_does_not(self):
        self.queue.mkdir(parents=True)
        with closing(sqlite3.connect(self.inbox)) as writer:
            writer.execute("CREATE TABLE inbox (id INTEGER)")
            with Watcher({self.inbox: "queue"}) as watcher:
                uri = self.inbox.as_uri() + "?mode=ro"
                with closing(sqlite3.connect(uri, uri=True)) as reader:
                    self.assertEqual(reader.execute("SELECT * FROM inbox").fetchall(), [])
                self.assertEqual(watcher.wait(0.04), set())

                with writer:
                    writer.execute("INSERT INTO inbox VALUES (1)")
                self.expect(watcher, "queue")
                self.assertEqual(watcher.wait(0.04), set())

    def test_queue_journal_removal_wakes_after_database_write(self):
        self.queue.mkdir(parents=True)
        self.inbox.write_bytes(b"database")
        journal = self.inbox.with_suffix(".sqlite3-journal")
        journal.write_bytes(b"journal")
        with Watcher({self.inbox: "queue"}) as watcher:
            journal.unlink()
            self.assertEqual(watcher.wait(1), {"queue"})

    def test_worker_wake_and_quiet_idle(self):
        with Watcher({self.wal: "alerts"}) as watcher:
            before = time.monotonic()
            self.assertEqual(watcher.wait(0.04), set())
            self.assertGreaterEqual(time.monotonic() - before, 0.03)
            watcher.wake(None)
            self.assertEqual(watcher.wait(0), set())
            self.assertEqual(watcher.wait(0), set())


class ControlledPool:
    def __init__(self):
        self.jobs = []

    def submit(self, callback, *args):
        work = Future()
        self.jobs.append((callback, args, work))
        return work

    def finish(self, callback, result, *args):
        job = next(job for job in self.jobs if job[0] is callback and job[1] == args)
        self.jobs.remove(job)
        if isinstance(result, Exception):
            job[2].set_exception(result)
        else:
            job[2].set_result(result)


class ControlledWatcher:
    def __init__(self):
        self.changes = set()
        self.timeout = None
        self.retired = []

    def close_retired(self):
        self.retired.clear()

    def wait(self, timeout):
        self.timeout = timeout
        changes = self.changes
        self.changes = set()
        return changes

    def wake(self, _):
        pass


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.watcher = ControlledWatcher()
        self.pool = ControlledPool()
        self.alerts, self.inbox, self.send = object(), object(), object()
        fake_clock = patch("native_events.time.monotonic", return_value=0)
        self.clock = fake_clock.start()
        self.addCleanup(fake_clock.stop)
        self.scheduler = Scheduler(self.watcher, self.pool, self.pool, self.alerts, self.inbox, self.send)
        self.scheduler.step()

    def finish(self, callback, result, *args):
        self.pool.finish(callback, result, *args)
        self.scheduler.step()

    def event(self, changes, now):
        self.watcher.changes = changes
        self.clock.return_value = now
        self.scheduler.step()
        self.clock.return_value = now + 0.21
        self.scheduler.step()

    def test_initial_wake_then_distinct_queue_and_history_work(self):
        self.assertEqual([job[0] for job in self.pool.jobs], [self.alerts, self.inbox])
        self.finish(self.alerts, 0)
        self.finish(self.inbox, [])
        self.assertIsNone(self.watcher.timeout)

        self.event({"queue"}, 1)
        self.assertEqual([job[0] for job in self.pool.jobs], [self.inbox])
        self.finish(self.inbox, [(1, "thread-a", ("turn-1", "completed"))])
        self.assertEqual([(job[0], job[1]) for job in self.pool.jobs], [(self.send, (1,))])

        self.event({"alerts"}, 2)
        self.assertEqual([job[0] for job in self.pool.jobs], [self.send, self.alerts, self.inbox])

    def test_target_revision_allows_early_retry_and_caps_concurrency(self):
        eligible = [(1, "thread-a", 1), (2, "thread-b", 1), (3, "thread-c", 1)]
        self.finish(self.alerts, 0)
        self.finish(self.inbox, eligible)
        self.assertEqual([job[1] for job in self.pool.jobs], [(1,), (2,)])
        self.finish(self.send, 75, 1)
        self.assertEqual([job[1] for job in self.pool.jobs], [(2,), (3,)])
        self.finish(self.send, 0, 2)
        self.finish(self.send, 1, 3)
        self.finish(self.alerts, 0)
        self.assertEqual(self.pool.jobs, [])

        self.event({"alerts"}, 1)
        self.finish(self.alerts, 0)
        self.finish(self.inbox, eligible)
        self.assertEqual(self.pool.jobs, [])

        self.event({"alerts"}, 1.5)
        self.finish(self.alerts, 0)
        self.finish(self.inbox, [(1, "thread-a", 2), (3, "thread-c", 2)])
        self.assertEqual([(job[0], job[1]) for job in self.pool.jobs], [(self.send, (1,))])

    def advance(self, now):
        self.clock.return_value = now
        self.scheduler.step()

    def test_alert_failure_retries_then_returns_to_quiet_idle(self):
        self.finish(self.inbox, [])
        for delay in RETRY_DELAYS:
            self.finish(self.alerts, 1)
            self.assertEqual(self.pool.jobs, [])
            self.assertAlmostEqual(self.watcher.timeout, delay)
            retry_at = self.clock.return_value + delay
            self.advance(retry_at - 0.01)
            self.assertEqual(self.pool.jobs, [])
            self.advance(retry_at)
            self.assertEqual([job[0] for job in self.pool.jobs], [self.alerts])
        self.finish(self.alerts, 1)
        self.assertIsNone(self.watcher.timeout)
        self.assertEqual(self.pool.jobs, [])

    def test_pending_database_error_recovers_without_a_file_event(self):
        self.finish(self.alerts, 0)
        self.finish(self.inbox, sqlite3.OperationalError("locked"))
        self.assertEqual(self.pool.jobs, [])
        self.assertEqual(self.watcher.timeout, RETRY_DELAYS[0])
        self.advance(RETRY_DELAYS[0])
        self.finish(self.inbox, [(1, "thread-a", ("turn", "completed"))])
        self.assertEqual([(job[0], job[1]) for job in self.pool.jobs], [(self.send, (1,))])

    def test_idle_send_retry_rechecks_eligibility_and_is_finite(self):
        eligible = [(1, "thread-a", 1), (2, "thread-b", 1)]
        self.finish(self.alerts, 0)
        self.finish(self.inbox, eligible)
        self.finish(self.send, 1, 2)
        self.finish(self.alerts, 0)
        for delay in RETRY_DELAYS:
            self.finish(self.send, 75, 1)
            self.assertEqual(self.watcher.timeout, delay)
            self.assertEqual(self.pool.jobs, [])
            self.advance(self.clock.return_value + delay)
            self.assertEqual([job[0] for job in self.pool.jobs], [self.inbox])
            self.finish(self.inbox, eligible)
            self.assertEqual([(job[0], job[1]) for job in self.pool.jobs], [(self.send, (1,))])
        self.finish(self.send, 75, 1)
        self.assertIsNone(self.watcher.timeout)
        self.assertEqual(self.pool.jobs, [])

    def test_temporary_sender_failure_recovers_on_same_idle_revision(self):
        eligible = [(1, "thread-a", ("turn", "completed"))]
        self.finish(self.alerts, 0)
        self.finish(self.inbox, eligible)
        self.finish(self.send, 75, 1)
        self.advance(RETRY_DELAYS[0])
        self.finish(self.inbox, eligible)
        self.finish(self.send, 0, 1)
        self.assertIsNone(self.watcher.timeout)
        self.assertEqual(self.pool.jobs, [])

    def test_abnormal_sender_exit_wakes_reconciliation_once_without_retry(self):
        self.finish(self.alerts, 1)
        self.finish(self.inbox, [(1, "thread-a", 1)])
        self.assertEqual(self.watcher.timeout, RETRY_DELAYS[0])

        self.finish(self.send, -9, 1)
        self.assertEqual([job[0] for job in self.pool.jobs], [self.alerts])
        self.finish(self.alerts, 0)
        self.assertIsNone(self.watcher.timeout)
        self.advance(sum(RETRY_DELAYS))
        self.assertEqual(self.pool.jobs, [])

    def test_sender_retry_does_not_launch_if_request_no_longer_pending(self):
        self.finish(self.alerts, 0)
        self.finish(self.inbox, [(1, "thread-a", 1)])
        self.finish(self.send, 75, 1)
        self.advance(RETRY_DELAYS[0])
        self.finish(self.inbox, [])
        self.assertIsNone(self.watcher.timeout)
        self.assertEqual(self.pool.jobs, [])

    def test_replaced_vnode_is_retained_until_database_callbacks_finish(self):
        self.watcher.retired = [123]
        self.event({"alerts"}, 1)
        self.assertEqual(self.watcher.retired, [123])

        self.finish(self.alerts, 0)
        self.assertEqual(self.watcher.retired, [123])
        self.assertEqual([job[0] for job in self.pool.jobs], [self.inbox])
        self.assertIsNone(self.watcher.timeout)

        self.finish(self.inbox, [])
        self.assertEqual(self.watcher.retired, [])
        self.assertEqual([job[0] for job in self.pool.jobs], [self.alerts, self.inbox])

    def test_burst_debounces_and_continuous_events_have_a_deadline(self):
        debounce = Debounce()
        debounce.mark(0)
        debounce.mark(0.1)
        self.assertFalse(debounce.ready(0.2))
        self.assertTrue(debounce.ready(0.31))
        for index in range(10):
            now = index / 10
            debounce.mark(now)
            self.assertFalse(debounce.ready(now))
        self.assertTrue(debounce.ready(1.0))


if __name__ == "__main__":
    unittest.main()
