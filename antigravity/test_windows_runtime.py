import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import bridge
from antigravity_client import AntigravityClient, AntigravityError
from store import Store
import telegram_transport

if os.name == "nt":
    import winbridge


OWNER = 424242


@unittest.skipUnless(os.name == "nt", "requires native Windows filesystem and process APIs")
class WindowsAntigravityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = self.root / "antigravity-bridge"
        for target, value in (("bridge.OWNER_ID", OWNER), ("telegram_transport.OWNER_ID", OWNER),
                              ("telegram_transport.BOT_USERNAME", "AntigravityFixtureBot")):
            override = patch(target, value)
            override.start()
            self.addCleanup(override.stop)

    def test_private_store_accepts_only_owner_and_deduplicates_updates(self):
        store = Store(self.state)
        self.addCleanup(store.close)
        winbridge.verify_private(self.state)
        winbridge.verify_private(self.state / "state.sqlite3")
        store.set_setting("selected_conversation_id", "test-conversation")
        telegram = Mock()
        client = Mock()
        runtime = bridge.Bridge(telegram, store, client, 100)
        message = {
            "chat": {"id": OWNER, "type": "private"}, "from": {"id": OWNER, "is_bot": False},
            "text": "Review the Café report 📄", "message_id": 8,
        }
        runtime.apply({"update_id": 1, "message": message | {"from": {"id": OWNER + 1, "is_bot": False}}})
        runtime.apply({"update_id": 2, "message": message | {"chat": {"id": OWNER, "type": "group"}}})
        self.assertIsNone(store.next_pending())
        runtime.apply({"update_id": 3, "message": message})
        runtime.apply({"update_id": 3, "message": message})
        pending = list(store.db.execute("SELECT conversation_id,text FROM inbox"))
        self.assertEqual([tuple(row) for row in pending], [("test-conversation", message["text"])])
        client.send_message_as_user.assert_not_called()
        telegram.request.assert_not_called()

    def test_two_windows_handles_cannot_acquire_the_same_bridge_lock(self):
        winbridge.private_dir(self.state)
        lock_path = self.state / "bridge.lock"
        with (
            os.fdopen(winbridge.open_lock(lock_path), "r+b") as first,
            os.fdopen(winbridge.open_lock(lock_path), "r+b") as second,
        ):
            self.assertTrue(bridge.acquire_lock_with_retry(first, timeout=0))
            self.assertFalse(bridge.acquire_lock_with_retry(second, timeout=0))
            winbridge.flock(first, winbridge.LOCK_UN)
            self.assertTrue(bridge.acquire_lock_with_retry(second, timeout=0))

    def test_startup_requires_desktop_sidecar_credentials(self):
        with (
            patch.object(sys, "argv", ["bridge.py", "--state", str(self.state)]),
            patch.dict(os.environ, {"ANTIGRAVITY_LS_ADDRESS": "", "ANTIGRAVITY_CSRF_TOKEN": ""}),
            patch.object(bridge, "read_token") as read_token,
        ):
            with self.assertRaisesRegex(SystemExit, "launch via Antigravity sidecar"):
                bridge.main()
            read_token.assert_not_called()

    def test_windows_agentapi_uses_local_exe_and_passes_prompt_as_one_argument(self):
        executable = self.root / "Fixtures with spaces" / "agentapi.exe"
        executable.parent.mkdir()
        executable.touch()
        prompt = 'Review the "Café" report 📄\n& do not invoke a command'
        result = Mock(returncode=0, stdout='{"accepted":true}')
        with (
            patch("antigravity_client.DEFAULT_AGENTAPI_BIN", executable),
            patch("antigravity_client.subprocess.run", return_value=result) as run,
        ):
            client = AntigravityClient("127.0.0.1:12345", "fixture-csrf", agentapi_exe="")
            self.assertEqual(client.send_message_as_user("fixture-conversation", prompt), {"accepted": True})
            expected = [str(executable), "send-message", "--as-user", "fixture-conversation", prompt]
            self.assertEqual(run.call_args.args[0], expected)
            self.assertEqual(run.call_args.kwargs["encoding"], "utf-8")
            self.assertEqual(run.call_args.kwargs["cwd"], executable.parent)
            self.assertFalse(run.call_args.kwargs.get("shell", False))
            client.agentapi_exe = str(executable)
            client.send_message_as_user("fixture-conversation", prompt)
            self.assertEqual(run.call_args.args[0], [str(executable), "agentapi", *expected[1:]])
            run.reset_mock()
            for value in ("agentapi.exe", r"\\server\share\agentapi.exe", r"C:\path\agentapi.cmd"):
                client.agentapi_exe = value
                with self.assertRaisesRegex(AntigravityError, "agentapi.exe is unavailable"):
                    client.send_message_as_user("fixture-conversation", prompt)
            client.agentapi_exe = str(executable)
            client.ls_address = "https://example.invalid"
            with self.assertRaisesRegex(AntigravityError, "loopback"):
                client.send_message_as_user("fixture-conversation", prompt)
            run.assert_not_called()

    def test_uses_windows_protected_token_and_private_state(self):
        token = "424242:synthetic-antigravity"
        winbridge.save_token("antigravity", token, self.root)
        path = winbridge.token_path("antigravity", self.root)
        self.assertNotIn(token.encode("ascii"), path.read_bytes())
        credential = winbridge.read_token
        with patch.object(winbridge, "read_token", side_effect=lambda provider: credential(provider, self.root)):
            self.assertEqual(telegram_transport.read_token(), token)
            path.unlink()
            with self.assertRaisesRegex(RuntimeError, "Windows pairing"):
                telegram_transport.read_token()

    def test_already_missing_and_reused_parent_trigger_shutdown(self):
        fired = threading.Event()
        with patch.object(winbridge, "process_start", return_value=None):
            watcher = bridge.ParentDeathWatcher(fired.set, ppid_fn=lambda: 12345)
            self.addCleanup(watcher.stop)
            watcher.start()
            self.assertTrue(fired.is_set())
        fired.clear()
        with patch.object(winbridge, "process_start", side_effect=("original", "reused")):
            watcher = bridge.ParentDeathWatcher(fired.set, ppid_fn=lambda: 12345, poll_interval=0.01)
            self.addCleanup(watcher.stop)
            watcher.start()
            self.assertTrue(fired.wait(2))

    def test_real_parent_lifecycle_uses_read_only_process_probe(self):
        fired = threading.Event()
        with subprocess.Popen(
            [sys.executable, "-c", "input()"], stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ) as child:
            watcher = bridge.ParentDeathWatcher(fired.set, ppid_fn=lambda: child.pid, poll_interval=0.01)
            try:
                watcher.start()
                self.assertFalse(fired.wait(0.05))
                self.assertIsNone(child.poll())
                child.stdin.close()
                child.wait(timeout=5)
                self.assertTrue(fired.wait(2))
            finally:
                watcher.stop()
