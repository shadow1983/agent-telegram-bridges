"""Wake the local Codex Telegram bridge on database changes."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
import math
import os
from pathlib import Path
import select
import sqlite3
import stat
import subprocess
import sys
import time

if os.name == "nt":
    import ntsecuritycon
    import pywintypes
    import win32con
    import win32event
    import win32file
    import winerror
    import winbridge
else:
    INVALIDATED = select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME | select.KQ_NOTE_REVOKE
    CHANGED = select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND | select.KQ_NOTE_ATTRIB
MAX_SENDERS = 2
RETRY_DELAYS = (2.0, 8.0, 30.0)
FILE_ACTION_MODIFIED = 3  # FILE_NOTIFY_INFORMATION action from winnt.h


class KqueueWatcher:
    def __init__(self, paths):
        self.paths = paths
        self.queue_dirs = {path.parent for path, label in paths.items() if label == "queue"}
        self.parents = sorted(
            {directory for path in paths for directory in (path.parent, path.parent.parent)},
            key=lambda path: len(path.parts),
        )
        self.files = {}
        self.targets = {}
        self.retired = []
        self.kqueue = select.kqueue()
        self.read_fd, self.write_fd = os.pipe()
        try:
            os.set_blocking(self.read_fd, False)
            os.set_blocking(self.write_fd, False)
            self.kqueue.control([
                select.kevent(self.read_fd, filter=select.KQ_FILTER_READ, flags=select.KQ_EV_ADD),
            ], 0)
            self.reconcile()
        except BaseException:
            self.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        for path in list(self.files):
            self.unwatch(path)
        self.close_retired()
        self.kqueue.close()
        os.close(self.read_fd)
        os.close(self.write_fd)

    def unwatch(self, path):
        fd, _ = self.files.pop(path)
        del self.targets[fd]
        # Closing a descriptor can release this process's SQLite locks on that inode.
        self.retired.append(fd)

    def close_retired(self):
        for fd in self.retired:
            os.close(fd)
        self.retired.clear()

    def observe(self, path, is_directory=False):
        expected_type = stat.S_ISDIR if is_directory else stat.S_ISREG
        identity = None
        try:
            info = path.stat(follow_symlinks=False)
            if expected_type(info.st_mode):
                identity = info.st_dev, info.st_ino
        except (FileNotFoundError, NotADirectoryError):
            pass

        previous = self.files.get(path)
        if previous is not None:
            if previous[1] == identity:
                return identity
            self.unwatch(path)
        if identity is None:
            return None

        try:
            fd = os.open(path, os.O_EVTONLY | os.O_NOFOLLOW)
        except (FileNotFoundError, NotADirectoryError):
            return None
        try:
            info = os.fstat(fd)
            if not expected_type(info.st_mode):
                os.close(fd)
                return None
            self.kqueue.control([
                select.kevent(fd, filter=select.KQ_FILTER_VNODE,
                              flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                              fflags=CHANGED | INVALIDATED),
            ], 0)
        except BaseException:
            os.close(fd)
            raise
        actual = info.st_dev, info.st_ino
        self.files[path] = fd, actual
        self.targets[fd] = path
        return actual

    def reconcile(self):
        directories = set()
        for path in self.parents:
            while self.observe(path, is_directory=True) is None and path != path.parent:
                path = path.parent
            directories.add(path)

        changes = set()
        for path, label in self.paths.items():
            previous = self.files.get(path, (None, None))[1]
            if self.observe(path) != previous:
                changes.add(label)
                if label == "queue":
                    changes.add("alerts")
        for path in self.files.keys() - self.paths.keys() - directories:
            self.unwatch(path)
        return changes

    def wait(self, timeout=None):
        """Return changes to watched paths or wake for completed background work."""
        changes = set()
        reconcile = False
        events = self.kqueue.control([], len(self.targets) + len(self.retired) + 1, timeout)
        for event in events:
            if event.ident == self.read_fd:
                try:
                    while os.read(self.read_fd, 4096):
                        pass
                except BlockingIOError:
                    pass
                continue
            path = self.targets.get(event.ident)
            if path is None:
                continue
            if path in self.paths:
                changes.add(self.paths[path])
            if path in self.queue_dirs:
                # A rollback journal can disappear after the last database write.
                changes.add("queue")
            if path not in self.paths or event.fflags & INVALIDATED:
                reconcile = True
        if reconcile:
            changes.update(self.reconcile())
        return changes

    def wake(self, _):
        try:
            os.write(self.write_fd, b"\0")
        except BlockingIOError:
            pass


class WindowsDirectory:
    def __init__(self, path, identity):
        winbridge.verify_path(path)
        self.identity = identity
        self.buffer = win32file.AllocateReadBuffer(32 * 1024)
        self.event = win32event.CreateEvent(None, True, False, None)
        self.overlapped = pywintypes.OVERLAPPED()
        self.overlapped.hEvent = self.event
        self.handle = None
        self.pending = False
        try:
            self.handle = win32file.CreateFile(
                str(path), ntsecuritycon.FILE_LIST_DIRECTORY,
                win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE | win32con.FILE_SHARE_DELETE,
                None, win32con.OPEN_EXISTING,
                win32con.FILE_FLAG_BACKUP_SEMANTICS | win32con.FILE_FLAG_OVERLAPPED
                | win32file.FILE_FLAG_OPEN_REPARSE_POINT, None,
            )
            attributes = win32file.GetFileInformationByHandle(self.handle)[0]
            if attributes & win32con.FILE_ATTRIBUTE_REPARSE_POINT:
                raise OSError("Cannot watch a directory reparse point")
            self.arm()
        except BaseException:
            self.close()
            raise

    def arm(self):
        win32event.ResetEvent(self.event)
        win32file.ReadDirectoryChangesW(
            self.handle, self.buffer, False,
            win32con.FILE_NOTIFY_CHANGE_FILE_NAME | win32con.FILE_NOTIFY_CHANGE_DIR_NAME
            | win32con.FILE_NOTIFY_CHANGE_LAST_WRITE | win32con.FILE_NOTIFY_CHANGE_SIZE
            | win32con.FILE_NOTIFY_CHANGE_ATTRIBUTES,
            self.overlapped,
        )
        self.pending = True

    def changes(self):
        self.pending = False
        try:
            size = win32file.GetOverlappedResult(self.handle, self.overlapped, False)
        except pywintypes.error as error:
            if error.winerror != winerror.ERROR_NOTIFY_ENUM_DIR:
                raise
            size = 0
        changes = win32file.FILE_NOTIFY_INFORMATION(self.buffer, size) if size else None
        self.arm()
        return changes

    def close(self):
        try:
            if self.handle is not None:
                if self.pending:
                    # This thread issued the read. Keep the buffer alive until cancellation completes.
                    with suppress(pywintypes.error):
                        win32file.CancelIo(self.handle)
                    with suppress(pywintypes.error):
                        win32file.GetOverlappedResult(self.handle, self.overlapped, True)
                self.handle.Close()
        finally:
            self.event.Close()


class WindowsWatcher:
    def __init__(self, paths):
        self.paths = dict(paths)
        self.queues = {path for path, label in paths.items() if label == "queue"}
        for queue in self.queues:
            for suffix in ("-journal", "-wal"):
                self.paths[queue.with_name(queue.name + suffix)] = "queue"
        self.watches = {}
        self.retired = ()  # Windows watches directories without opening SQLite files.
        self.wake_event = win32event.CreateEvent(None, False, False, None)
        try:
            self.reconcile()
        except BaseException:
            self.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        try:
            for watch in self.watches.values():
                watch.close()
            self.watches.clear()
        finally:
            self.wake_event.Close()

    def close_retired(self):
        pass

    def reconcile(self):
        files = {}
        topology = {}
        for path, label in self.paths.items():
            directory = path.parent
            while directory != directory.parent and not directory.is_dir():
                directory = directory.parent
            if directory == path.parent:
                files.setdefault(directory, {})[path.name.casefold()] = (path, label)
                if directory == directory.parent:
                    continue
                name, directory = directory.name, directory.parent
            else:
                name = path.parent.relative_to(directory).parts[0]
            topology.setdefault(directory, {}).setdefault(name.casefold(), set()).add(label)
        directories = files.keys() | topology.keys()
        for directory in directories:
            info = directory.lstat()
            identity = info.st_dev, info.st_ino
            existing = self.watches.get(directory)
            if existing is None or existing.identity != identity:
                replacement = WindowsDirectory(directory, identity)
                self.watches[directory] = replacement
                if existing is not None:
                    existing.close()
        for directory in self.watches.keys() - directories:
            self.watches.pop(directory).close()
        self.files, self.topology = files, topology

    def wait(self, timeout=None):
        watches = list(self.watches.items())
        handles = [self.wake_event, *(watch.event for _, watch in watches)]
        milliseconds = win32event.INFINITE if timeout is None else math.ceil(max(0, timeout) * 1000)
        index = win32event.WaitForMultipleObjects(handles, False, milliseconds) - win32event.WAIT_OBJECT_0
        if index == 0 or index == win32event.WAIT_TIMEOUT - win32event.WAIT_OBJECT_0:
            return set()
        directory, watch = watches[index - 1]
        files = self.files.get(directory, {})
        topology = self.topology.get(directory, {})
        try:
            events = watch.changes()
        except pywintypes.error as error:
            if error.winerror not in (winerror.ERROR_ACCESS_DENIED, winerror.ERROR_INVALID_HANDLE,
                                      winerror.ERROR_FILE_NOT_FOUND, winerror.ERROR_PATH_NOT_FOUND,
                                      winerror.ERROR_OPERATION_ABORTED):
                raise
            self.watches.pop(directory).close()
            events = None
        changes = set()
        reconcile = events is None
        if reconcile:
            # A full buffer or replaced directory invalidates the queued names.
            changes.update(label for _, label in files.values())
            changes.update(label for labels in topology.values() for label in labels)
        else:
            for action, filename in events:
                name = filename.casefold()
                modified = action == FILE_ACTION_MODIFIED
                if name in files:
                    path, label = files[name]
                    changes.add(label)
                    if path in self.queues and not modified:
                        changes.add("alerts")
                if name in topology and not modified:
                    changes.update(topology[name])
                    reconcile = True
        if reconcile:
            self.reconcile()
        return changes

    def wake(self, _):
        win32event.SetEvent(self.wake_event)


Watcher = WindowsWatcher if os.name == "nt" else KqueueWatcher


class Debounce:
    def __init__(self):
        self.event_deadline = None
        self.limit = None
        self.retry_at = None
        self.failures = 0

    @property
    def deadline(self):
        return self.retry_at if self.retry_at is not None else self.event_deadline

    def failed(self, now):
        if self.failures < len(RETRY_DELAYS):
            self.retry_at = now + RETRY_DELAYS[self.failures]
            self.failures += 1
        else:
            self.failures = 0

    def mark(self, now, *, immediate=False):
        if immediate:
            self.event_deadline = self.limit = now
            self.retry_at = None
            return
        if self.limit is None:
            self.limit = now + 1.0
        self.event_deadline = min(now + 0.20, self.limit)

    def ready(self, now):
        if self.deadline is None or self.deadline > now:
            return False
        self.event_deadline = self.limit = self.retry_at = None
        return True


class Scheduler:
    def __init__(self, watcher, database_pool, sender_pool, refresh_alerts, read_pending, send_request):
        self.watcher = watcher
        self.database_pool = database_pool
        self.sender_pool = sender_pool
        self.refresh_alerts = refresh_alerts
        self.read_pending = read_pending
        self.send_request = send_request
        self.alerts = Debounce()
        self.inbox = Debounce()
        self.alert_work = None
        self.inbox_work = None
        self.senders = {}
        self.pending = []
        self.pending_checked_at = None
        self.inbox_started_at = None
        self.deferred = {}
        self.finished = set()
        self.alerts.event_deadline = self.inbox.event_deadline = time.monotonic()

    def submit(self, pool, callback, *args):
        work = pool.submit(callback, *args)
        work.add_done_callback(self.watcher.wake)
        return work

    def collect(self, now):
        if self.alert_work is not None and self.alert_work.done():
            if self.alert_work.result() == 0:
                self.alerts.failures = 0
            else:
                self.alerts.failed(now)
            self.alert_work = None

        for request_id, (_, revision, work) in list(self.senders.items()):
            if not work.done():
                continue
            status = work.result()
            # Only a definitely pre-claim outcome can be retried.
            if status == 75:
                previous_revision, retries, _ = self.deferred.get(request_id, (revision, 0, None))
                if previous_revision != revision:
                    retries = 0
                retry_at = now + RETRY_DELAYS[retries] if retries < len(RETRY_DELAYS) else None
                self.deferred[request_id] = (revision, retries + 1, retry_at)
            else:
                self.finished.add(request_id)
                self.deferred.pop(request_id, None)
                if status != 0:
                    # A crash can leave a claim without another history write.
                    self.alerts.mark(now, immediate=True)
            del self.senders[request_id]

        if self.inbox_work is not None and self.inbox_work.done():
            try:
                self.pending = self.inbox_work.result()
            except (OSError, RuntimeError, sqlite3.Error, ValueError):
                self.pending = []
                self.inbox.failed(now)
            else:
                self.pending_checked_at = self.inbox_started_at
                self.inbox.failures = 0
            self.inbox_work = None

    def start_senders(self):
        active_threads = {thread_id for thread_id, _, _ in self.senders.values()}
        retry_deadlines = []
        for request_id, thread_id, revision in self.pending:
            if len(self.senders) >= MAX_SENDERS:
                return None
            if thread_id in active_threads or request_id in self.finished:
                continue
            deferred = self.deferred.get(request_id)
            if deferred is not None and deferred[0] == revision:
                retry_at = deferred[2]
                if retry_at is None:
                    continue
                if self.pending_checked_at < retry_at:
                    retry_deadlines.append(retry_at)
                    continue
            work = self.submit(self.sender_pool, self.send_request, request_id)
            self.senders[request_id] = (thread_id, revision, work)
            active_threads.add(thread_id)
        if retry_deadlines and len(self.senders) < MAX_SENDERS:
            return min(retry_deadlines)
        return None

    def step(self):
        now = time.monotonic()
        self.collect(now)
        retry_at = self.start_senders()
        if self.alert_work is None and self.inbox_work is None:
            self.watcher.close_retired()
        if not self.watcher.retired:
            if self.alert_work is None and self.alerts.ready(now):
                self.alert_work = self.submit(self.database_pool, self.refresh_alerts)
            if self.inbox_work is None:
                scheduled = self.inbox.ready(now)
                # A retry must recheck eligibility after its backoff, even during quiet idle.
                if scheduled or (retry_at is not None and retry_at <= now):
                    self.inbox_started_at = now
                    self.inbox_work = self.submit(self.database_pool, self.read_pending)

        deadlines = [
            timer.deadline for timer, work in ((self.alerts, self.alert_work), (self.inbox, self.inbox_work))
            if not self.watcher.retired and work is None and timer.deadline is not None
        ]
        if not self.watcher.retired and self.inbox_work is None and retry_at is not None:
            deadlines.append(retry_at)
        timeout = max(0, min(deadlines) - time.monotonic()) if deadlines else None
        changes = self.watcher.wait(timeout)
        now = time.monotonic()
        if "alerts" in changes:
            self.alerts.mark(now)
        if changes:
            self.inbox.mark(now)


def send(request_id):
    script = Path(__file__).with_name("native_send.py")
    try:
        return subprocess.run(
            [sys.executable, "-B", str(script), "--request-id", str(request_id)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            check=False,
        ).returncode
    except OSError:
        return 75


def main():
    from native_alerts import CODEX_STATE, CONFIG_NAME, main as alerts
    from native_queue import STATE
    from native_send import pending_requests
    from telegram_transport import require_configuration

    if os.name == "nt":
        winbridge.ensure_stdio()
    try:
        require_configuration()
    except RuntimeError as error:
        sys.exit(str(error))

    if os.name != "nt":
        os.umask(0o077)
    paths = {
        CODEX_STATE / "state_5.sqlite": "alerts",
        CODEX_STATE / "state_5.sqlite-wal": "alerts",
        CODEX_STATE / "thread_history_1.sqlite": "alerts",
        CODEX_STATE / "thread_history_1.sqlite-wal": "alerts",
        STATE / CONFIG_NAME: "alerts",
        STATE / "queue.sqlite3": "queue",
    }
    # Queue's file permission check opens and closes a raw database descriptor.
    # Keep it from running concurrently with the read-only pending-request query.
    with (
        Watcher(paths) as watcher,
        ThreadPoolExecutor(max_workers=1) as database_pool,
        ThreadPoolExecutor(max_workers=MAX_SENDERS) as sender_pool,
    ):
        scheduler = Scheduler(watcher, database_pool, sender_pool, lambda: alerts(["poll"]),
                              lambda: pending_requests(STATE, CODEX_STATE), send)
        while True:
            scheduler.step()


if __name__ == "__main__":
    main()
