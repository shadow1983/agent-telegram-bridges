"""Verify native Windows resources with disposable local fixtures."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from uuid import uuid4

if sys.platform == "win32":
    import pywintypes
    import win32security

    import win_jobs
    import winbridge
    from test_installer import TOKENS


@unittest.skipUnless(sys.platform == "win32", "requires native Windows resources")
class WindowsNativeTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="bridge-ci-")))
        self.home = directory / "Café Test User"
        self.home.mkdir()

    def test_real_acl_rejects_public_grant_and_hard_link(self):
        directory = winbridge.private_dir(self.home / "Café Private Data")
        path = directory / "fixture.txt"
        winbridge.write_file(path, b"fixture")
        winbridge.verify_private(directory)
        descriptor = win32security.GetFileSecurity(str(path), winbridge.SECURITY_INFO)
        self.assertEqual(win32security.ConvertSidToStringSid(descriptor.GetSecurityDescriptorOwner()),
                         winbridge.user_sid())
        winbridge.verify_security(descriptor, require_user_owner=True)

        link = directory / "second name.txt"
        os.link(path, link)
        with self.assertRaisesRegex(OSError, "unexpected type or link"):
            winbridge.read_file(path)
        link.unlink()
        public = win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
            winbridge.security_sddl() + "(A;;FR;;;WD)", win32security.SDDL_REVISION_1)
        win32security.SetFileSecurity(str(path), win32security.DACL_SECURITY_INFORMATION, public)
        with self.assertRaisesRegex(OSError, "unsafe ownership or permissions"):
            winbridge.read_file(path)
        self.assertEqual(winbridge.read_file(path, private=False), b"fixture")

    def test_real_file_lock_excludes_a_second_process_and_releases(self):
        directory = winbridge.private_dir(self.home / "private")
        path = directory / "shared lock"
        source = """
import os
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import winbridge
fd = winbridge.open_lock(Path(sys.argv[2]))
try:
    winbridge.flock(fd, winbridge.LOCK_EX | winbridge.LOCK_NB)
except BlockingIOError:
    raise SystemExit(7)
finally:
    os.close(fd)
"""
        argv = [sys.executable, "-I", "-B", "-X", "utf8", "-c", source,
                str(Path(winbridge.__file__).parent), str(path)]
        with os.fdopen(winbridge.open_lock(path), "r+b") as lock:
            winbridge.flock(lock, winbridge.LOCK_EX | winbridge.LOCK_NB)
            blocked = subprocess.run(argv, capture_output=True, encoding="utf-8", timeout=15)
            self.assertEqual(blocked.returncode, 7, blocked.stderr)
            winbridge.flock(lock, winbridge.LOCK_UN)
            released = subprocess.run(argv, capture_output=True, encoding="utf-8", timeout=15)
            self.assertEqual(released.returncode, 0, released.stderr)

    def test_real_dpapi_keeps_ciphertext_private_and_binds_it_to_provider(self):
        token = TOKENS["codex"]
        winbridge.save_token("codex", token, self.home)
        secret = winbridge.token_path("codex", self.home)
        winbridge.verify_private(secret.parent)
        winbridge.verify_private(secret)
        ciphertext = winbridge.read_file(secret)
        self.assertTrue(ciphertext and token.encode("ascii") not in ciphertext, "DPAPI persisted plaintext.")
        self.assertTrue(winbridge.read_token("codex", self.home) == token, "DPAPI round trip failed.")
        with self.assertRaisesRegex(OSError, "changed during this operation"):
            winbridge.save_token("codex", TOKENS["claude"], self.home)
        self.assertTrue(winbridge.read_token("codex", self.home) == token, "Existing credential was replaced.")

        other = winbridge.token_path("claude", self.home)
        winbridge.write_file(other, ciphertext)
        with self.assertRaisesRegex(OSError, "could not read the paired bot token") as failure:
            winbridge.read_token("claude", self.home)
        self.assertFalse(token in str(failure.exception), "DPAPI error exposed the synthetic token.")
        winbridge.write_file(secret, b"corrupt fixture", previous=ciphertext)
        with self.assertRaisesRegex(OSError, "could not read the paired bot token"):
            winbridge.read_token("codex", self.home)

    def test_process_check_distinguishes_live_child_and_exited_child(self):
        with subprocess.Popen([sys.executable, "-B", "-c", "import time; time.sleep(30)"],
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL) as child:
            try:
                self.assertTrue(winbridge.process_alive(child.pid))
                self.assertIsNotNone(winbridge.process_start(child.pid))
            finally:
                if child.poll() is None:
                    child.terminate()
                child.wait(timeout=15)
            self.assertFalse(winbridge.process_alive(child.pid))
            self.assertIsNone(winbridge.process_start(child.pid))


@unittest.skipUnless(sys.platform == "win32" and os.environ.get("GITHUB_ACTIONS") == "true",
                     "requires the disposable Windows GitHub Actions runner")
class WindowsTaskSchedulerTests(unittest.TestCase):
    NOT_LOGGED_ON = 0x80041320

    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="bridge-task-ci-")))
        self.runtime = winbridge.private_dir(directory / "Café Test Task")
        self.script = "dummy process.py"
        self.args = ["Café Task Output.txt"]
        self.marker = self.runtime / self.args[0]
        winbridge.write_file(self.runtime / self.script, b"""
import os
from pathlib import Path
import sys
import time
marker = Path(sys.argv[1])
temporary = marker.with_suffix(".tmp")
temporary.write_text(str(os.getpid()), encoding="ascii")
os.replace(temporary, marker)
time.sleep(45)
""")
        self.scheduler = win_jobs.Scheduler()
        self.label = f"agent-telegram-ci-{uuid4().hex}"
        self.expected = self.label, self.runtime, self.script, self.args
        self.assertIsNone(self.scheduler.get(*self.expected, managed=True))
        self.addCleanup(self.remove_task)

    def remove_task(self):
        folder = self.scheduler.folder
        name = self.scheduler.name(self.label)
        try:
            task = folder.GetTask(name)
        except pywintypes.com_error as error:
            if win_jobs._error_codes(error) & {0x80070002, 0x80070003}:
                return
            raise
        definition = task.Definition
        self.assertEqual(definition.RegistrationInfo.Source, win_jobs.MARKER)
        self.assertEqual(definition.Actions.Item(1).WorkingDirectory, str(self.runtime))
        try:
            task.Enabled = False
            if task.GetInstances(0).Count:
                task.Stop(0)
        finally:
            folder.DeleteTask(name, 0)

    def register_without_starting(self):
        real_get = self.scheduler.get

        class RegistrationOnlyTask:
            def __init__(self, task):
                self.task = task

            def __getattr__(self, name):
                return getattr(self.task, name)

            @property
            def Enabled(self):
                return self.task.Enabled

            @Enabled.setter
            def Enabled(self, enabled):
                self.task.Enabled = enabled

            def Run(self, _):
                pass

        def get_for_registration(*args, **kwargs):
            task = real_get(*args, **kwargs)
            return RegistrationOnlyTask(task) if task is not None else None

        with mock.patch.object(self.scheduler, "get", side_effect=get_for_registration):
            self.scheduler.install(*self.expected)
        return real_get(*self.expected, managed=True)

    def test_real_registration_owner_guard_enable_and_stop(self):
        task = self.register_without_starting()
        self.assertIsNotNone(task)
        principal = task.Definition.Principal
        self.assertEqual(principal.LogonType, win_jobs.TASK_LOGON_INTERACTIVE_TOKEN)
        self.assertEqual(principal.RunLevel, win_jobs.TASK_RUNLEVEL_LUA)
        descriptor = win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
            task.GetSecurityDescriptor(winbridge.SECURITY_INFO), win32security.SDDL_REVISION_1)
        winbridge.verify_security(descriptor, require_user_owner=True)
        with self.assertRaisesRegex(win_jobs.JobError, "does not match the managed bridge"):
            self.scheduler.get(*self.expected, managed=False)
        with self.assertRaisesRegex(win_jobs.JobError, "does not match the managed bridge"):
            self.scheduler.stop(self.label, self.runtime, self.script, ["other.txt"])
        self.assertEqual(self.scheduler.state(*self.expected, managed=True), "ready")
        self.scheduler.stop(*self.expected)
        self.assertEqual(self.scheduler.state(*self.expected, managed=True), "stopped")
        self.register_without_starting()
        self.assertEqual(self.scheduler.state(*self.expected, managed=True), "ready")

    def wait_for_process(self, task, *, allow_missing_token=False):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if self.marker.exists():
                pid = int(self.marker.read_text(encoding="ascii"))
                self.assertTrue(winbridge.process_alive(pid))
                self.assertEqual(self.scheduler.state(*self.expected, managed=True), "running")
                return pid
            if allow_missing_token and (task.LastTaskResult & 0xffffffff) == self.NOT_LOGGED_ON:
                self.skipTest("Task Scheduler reported that the current user has no interactive logon token.")
            time.sleep(0.1)
        self.fail(f"The dummy process did not start (task state {task.State}, result 0x{task.LastTaskResult & 0xffffffff:08x}).")

    def assert_process_exited(self, pid):
        deadline = time.monotonic() + 5
        while winbridge.process_alive(pid):
            if time.monotonic() >= deadline:
                self.fail("The dummy task process remained alive after stop.")
            time.sleep(0.1)

    def test_real_dummy_process_runs_stops_and_restarts(self):
        task = self.register_without_starting()
        try:
            task.Run(None)
        except pywintypes.com_error as error:
            if self.NOT_LOGGED_ON in win_jobs._error_codes(error):
                self.skipTest("Task Scheduler reported that the current user has no interactive logon token.")
            raise
        pid = self.wait_for_process(task, allow_missing_token=True)
        self.scheduler.stop(*self.expected)
        self.assertEqual(self.scheduler.state(*self.expected, managed=True), "stopped")
        self.assert_process_exited(pid)
        self.marker.unlink()

        self.scheduler.install(*self.expected)
        restarted_pid = self.wait_for_process(task)
        self.assertNotEqual(restarted_pid, pid)
        self.scheduler.stop(*self.expected)
        self.assert_process_exited(restarted_pid)
