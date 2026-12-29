import asyncio
from contextlib import asynccontextmanager, closing
import io
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import bootstrap
from native_alerts import current_routes, read_config, read_only, save_config, sidebar_rows
from native_bridge import Bridge
from native_dispatch import orphaned_sender
from native_events import WindowsWatcher
from native_queue import Queue
import native_send
from test_native_send import FakeAppServer, THREAD
from test_support import OWNER_ID, pair_test_bot
import telegram_transport

if os.name == "nt":
    import winbridge


DESKTOP_SCHEMA = """
    CREATE TABLE threads (
        id TEXT, name TEXT, preview TEXT, originator TEXT,
        thread_source TEXT, creator_account_id TEXT, creator_user_id TEXT,
        archived INTEGER, source TEXT, attached_thread_parent_id TEXT,
        agent_path TEXT, agent_nickname TEXT, agent_role TEXT, cwd TEXT COLLATE NOCASE,
        project_id TEXT, recency_at_ms INTEGER, first_user_message TEXT
    );
    CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT, position INTEGER);
    CREATE TABLE project_roots (project_id TEXT, path TEXT COLLATE NOCASE);
"""
HISTORY_SCHEMA = """
    CREATE TABLE thread_turns (
        thread_id TEXT, turn_id TEXT, status TEXT, completed_at INTEGER,
        first_user_item_id TEXT, final_agent_item_id TEXT, rollout_ordinal INTEGER
    );
    CREATE TABLE thread_items (
        thread_id TEXT, turn_id TEXT, item_id TEXT, rollout_ordinal INTEGER,
        created_at_ms INTEGER, item_json TEXT, item_type TEXT
    );
"""


def sidebar_thread(db, thread_id, root, cwd, *, account="account"):
    with db:
        db.execute("INSERT INTO projects VALUES (?, 'Fixture project', 0)", (thread_id,))
        db.execute("INSERT INTO project_roots VALUES (?, ?)", (thread_id, root))
        db.execute("""
            INSERT INTO threads VALUES (?, 'Fixture chat', 'fixture prompt', 'Codex Desktop',
                'user', ?, 'user', 0, 'vscode', NULL, NULL, NULL, NULL, ?, ?, 0, 'fixture prompt')
        """, (thread_id, account, cwd, thread_id))


class WindowsSidebarTests(unittest.TestCase):
    def test_drive_paths_require_exact_native_sidebar_root(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.row_factory = sqlite3.Row
            db.executescript(DESKTOP_SCHEMA)
            eligible = {"native": r"C:\Workspace\Über", "slashes": "D:/projects/clock"}
            for name, path in eligible.items():
                sidebar_thread(db, name, path, path)
            for name, path in {
                "unc": r"\\server\share\project", "device": r"\\?\C:\work",
                "wsl": r"\\wsl.localhost\Debian\home\user", "relative": "C:work",
                "rooted": r"\project", "posix": "/workspace", "ads": r"C:\work:alt",
                "parent": r"C:\work\..\elsewhere", "dos-device": r"C:\work\NUL",
                "trimmed": "C:\\work. ", "colon": r"\:\Drive",
            }.items():
                sidebar_thread(db, name, path, path)
            sidebar_thread(db, "different-casing", r"C:\Project\Scope", r"c:\project\scope")
            sidebar_thread(db, "different-slashes", r"C:\workspace\scope", "C:/workspace/scope")
            self.assertEqual({row["id"]: row["root"] for row in sidebar_rows(db, windows=True)}, eligible)
            self.assertEqual([row["id"] for row in sidebar_rows(db, windows=False)], ["posix"])


@unittest.skipUnless(os.name == "nt", "requires native Windows filesystem and process APIs")
class WindowsRuntimeTests(unittest.TestCase):
    def setUp(self):
        pair_test_bot(self)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.state = self.root / "bridge"

    def test_source_helper_imports_windows_support_outside_checkout(self):
        environment = os.environ.copy()
        environment.pop("PYTHONPATH", None)
        result = subprocess.run(
            [sys.executable, "-X", "utf8", "-B", str(Path(bootstrap.__file__).absolute()), "--help"],
            cwd=self.root, env=environment, capture_output=True, text=True, encoding="utf-8", timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--check", result.stdout)
        self.assertFalse(self.state.exists())

    def test_private_bootstrap_notification_cutoff_owner_and_single_send(self):
        with closing(sqlite3.connect(self.root / "state_5.sqlite")) as desktop:
            desktop.executescript(DESKTOP_SCHEMA)
            sidebar_thread(desktop, THREAD, str(self.root), str(self.root))
            sidebar_thread(desktop, "wrong-owner", r"C:\Fixture", r"c:\Fixture", account="other")
        with closing(sqlite3.connect(self.root / "thread_history_1.sqlite")) as history:
            history.executescript(HISTORY_SCHEMA)
        with (
            patch.object(bootstrap, "STATE", self.state),
            patch.object(bootstrap, "CODEX_STATE", self.root),
            patch.object(bootstrap, "locate_codex_cli"),
            patch("sys.stdout", new_callable=io.StringIO),
        ):
            self.assertEqual(bootstrap.main(["--check"]), 0)
            self.assertFalse(self.state.exists())
            bootstrap.initialize(self.state, self.root)
            initial = read_config(self.state)
            self.assertEqual(bootstrap.main([]), 0)
            self.assertEqual(read_config(self.state), initial)
        with self.assertRaises(FileExistsError):
            save_config(self.state, initial | {"activated_at_ms": 1})
        winbridge.verify_private(self.state / "alerts.json")
        winbridge.verify_private(self.state / "bootstrap.lock")
        winbridge.verify_private(self.state / "queue.sqlite3")
        self.assertEqual([path.name for path in self.state.iterdir() if path.is_dir()], [])
        routes = current_routes(self.state, self.root)
        self.assertEqual(set(routes), {THREAD})
        body = 'Review the "Café" report 📄\nSecond line'
        server = FakeAppServer(self)

        @asynccontextmanager
        async def app_server(cwd):
            self.assertEqual(cwd, str(self.root))
            yield server

        with closing(Queue(self.state).db) as db:
            self.assertEqual(native_send.activation_floor(db), 0)
        queue = Queue(self.state)
        with closing(queue.db), patch.object(native_send, "app_server", app_server):
            queue.registry([{"thread_id": THREAD, "host_id": "local", "title": routes[THREAD]}])
            with queue.db:
                queue.set_setting("selected", queue.db.execute("SELECT route FROM registry").fetchone()[0])
            telegram = Mock()
            bridge = Bridge(telegram, queue, 234, routes=routes,
                            ingress_floor=int(time.time()) + 1)
            fresh = int(time.time()) + 5
            message = {
                "from": {"id": OWNER_ID, "is_bot": False}, "chat": {"id": OWNER_ID, "type": "private"},
                "date": fresh, "text": body, "message_id": 23,
            }
            bridge.apply({"update_id": 1, "message": message | {"from": {"id": OWNER_ID + 1, "is_bot": False}}})
            bridge.apply({"update_id": 2, "message": message | {"date": fresh - 60}})
            self.assertIsNone(queue.next_pending())
            bridge.apply({"update_id": 3, "message": message})
            bridge.apply({"update_id": 4, "message": message})
            pending = native_send.pending_requests(self.state, self.root)
            self.assertEqual(len(pending), 1)
            request_id = pending[0][0]
            for _ in range(2):
                self.assertEqual(asyncio.run(native_send.start_one(queue, self.state, self.root, request_id)), 0)
            sends = [params for method, params in server.calls if method == "turn/start"]
            self.assertEqual(len(sends), 1)
            self.assertTrue(sends[0]["input"][0]["text"].endswith("\n\n" + body))
            telegram.request.assert_not_called()

    def test_windows_native_directory_events_filter_queue_and_own_files(self):
        desktop = self.root / "desktop"
        desktop.mkdir()
        history = desktop / "thread_history_1.sqlite"
        queue = self.state / "queue.sqlite3"
        self.state.mkdir()
        with closing(sqlite3.connect(history)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("CREATE TABLE history(id INTEGER)")
            writer.commit()
            wal = history.with_name(history.name + "-wal")
            with WindowsWatcher({history: "alerts", wal: "alerts", queue: "queue"}) as watcher:
                self.assertEqual(watcher.wait(0.04), set())
                writer.execute("INSERT INTO history VALUES (1)")
                writer.commit()
                self.assertIn("alerts", self.get_event(watcher, "alerts"))
                self.drain(watcher)
                with closing(sqlite3.connect(queue)) as ingress:
                    ingress.execute("CREATE TABLE requests(id INTEGER)")
                    ingress.commit()
                    self.assertIn("queue", self.get_event(watcher, "queue"))
                    self.drain(watcher)
                    ingress.execute("INSERT INTO requests VALUES (1)")
                    ingress.commit()
                    self.assertEqual(self.get_event(watcher, "queue"), {"queue"})
        # Windows can report the final database write only when the writer closes.
        with WindowsWatcher({queue: "queue"}) as watcher:
            (self.state / "queue.sqlite3-shm").write_bytes(b"")
            (self.state / "diagnostic.log").write_text("fixture", encoding="utf-8")
            with closing(read_only(queue)) as reader:
                self.assertEqual(reader.execute("SELECT id FROM requests").fetchone()[0], 1)
            self.assertEqual(self.drain(watcher), set())
            timer = threading.Timer(0.05, watcher.wake, args=(None,))
            timer.start()
            try:
                start = time.monotonic()
                self.assertEqual(watcher.wait(5), set())
                self.assertLess(time.monotonic() - start, 3)
            finally:
                timer.join()

    def test_missing_then_replaced_directory_keeps_waking(self):
        history = self.root / "before" / "history.sqlite"
        retired = history.parent.with_name("renamed")
        with WindowsWatcher({history: "alerts"}) as watcher:
            history.parent.mkdir()
            history.write_bytes(b"first")
            self.get_event(watcher, "alerts")
            self.drain(watcher)
            history.parent.rename(retired)
            history.parent.mkdir()
            self.get_event(watcher, "alerts")
            self.drain(watcher)
            history.write_bytes(b"second")
            self.get_event(watcher, "alerts")

    @staticmethod
    def drain(watcher):
        events = set()
        deadline = time.monotonic() + 0.18
        while time.monotonic() < deadline:
            events.update(watcher.wait(max(0, deadline - time.monotonic())))
        return events

    def get_event(self, watcher, expected):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            events = watcher.wait(max(0, deadline - time.monotonic()))
            if expected in events:
                return events
        self.fail(f"No Windows directory event for {expected}")

    def test_cli_discovery_prefers_usable_desktop_cache_and_ignores_path(self):
        base = self.root / "OpenAI/Codex/bin"
        cached = base / "0123456789abcdef" / "codex.exe"
        cached.parent.mkdir(parents=True)
        cached.touch()
        other = base / "unknown-provider" / "codex.exe"
        other.parent.mkdir()
        other.touch()
        with (
            patch.dict(os.environ, {"LOCALAPPDATA": str(self.root), "PATH": str(other.parent)}),
            patch.object(native_send.subprocess, "run", return_value=Mock(stdout=b"codex-cli 0.0.1\n")) as launch,
            patch.object(native_send, "windows_store_candidates") as store,
        ):
            self.assertEqual(native_send.locate_codex_cli(), cached)
            self.assertEqual(launch.call_args.args[0], [str(cached), "--version"])
            store.assert_not_called()
        self.assertFalse(native_send.windows_local_path(r"\\server\share\untrusted"))
        with (
            patch.object(native_send, "windows_cli_candidates", return_value=[]),
            patch.object(native_send, "windows_store_candidates", return_value=[cached]),
            patch.object(native_send, "usable_windows_cli", return_value=True),
        ):
            self.assertEqual(native_send.locate_codex_cli(), cached)

    def test_windows_token_is_protected_and_lookup_fails_closed(self):
        token = "424242:windows-fixture"
        winbridge.save_token("codex", token, self.root)
        token_file = winbridge.token_path("codex", self.root)
        winbridge.verify_private(token_file)
        self.assertNotIn(token.encode("ascii"), token_file.read_bytes())
        credential = winbridge.read_token
        with patch.object(winbridge, "read_token", side_effect=lambda provider: credential(provider, self.root)):
            self.assertEqual(telegram_transport.read_token(), token)
            token_file.unlink()
            with self.assertRaisesRegex(RuntimeError, "Windows pairing"):
                telegram_transport.read_token()

    def test_sender_probe_does_not_signal_a_real_process_and_detects_pid_reuse(self):
        with subprocess.Popen(
            [sys.executable, "-c", "input()"], stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ) as child:
            started = winbridge.process_start(child.pid)
            self.assertIsInstance(started, str)
            proof = {"transport": "app_server", "sender_pid": child.pid, "sender_start": started}
            with patch("native_dispatch.os.kill", side_effect=AssertionError("unsafe PID signal")):
                self.assertFalse(orphaned_sender(proof))
                self.assertTrue(orphaned_sender(proof | {"sender_start": "earlier process"}))
                self.assertIsNone(child.poll())
                child.stdin.close()
                child.wait(timeout=5)
                self.assertTrue(orphaned_sender(proof))
