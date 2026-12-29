import contextlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import bootstrap
from native_alerts import CONFIG_NAME, read_config
from native_dispatch import ACTIVATION_KEY
from native_send import CODEX_CLI_PATHS, NativeError, locate_codex_cli
from telegram_transport import read_token
from test_support import OWNER_ID, pair_test_bot


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        pair_test_bot(self)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.state = self.root / "bridge"
        self.codex = self.root / "desktop"
        self.codex.mkdir()
        self.saved = self.state / CONFIG_NAME
        self.queue_path = self.state / "queue.sqlite3"
        for name, value in (("STATE", self.state), ("CODEX_STATE", self.codex)):
            override = patch.object(bootstrap, name, value)
            override.start()
            self.addCleanup(override.stop)
        verifier = patch.object(bootstrap, "locate_codex_cli")
        verifier.start()
        self.addCleanup(verifier.stop)
        self.desktop = sqlite3.connect(self.codex / "state_5.sqlite")
        self.addCleanup(self.desktop.close)
        self.desktop.executescript("""
            CREATE TABLE threads (
                id TEXT, name TEXT, preview TEXT, originator TEXT, thread_source TEXT,
                creator_account_id TEXT, creator_user_id TEXT, archived INTEGER, source TEXT,
                attached_thread_parent_id TEXT, agent_path TEXT, agent_nickname TEXT, agent_role TEXT,
                cwd TEXT, project_id TEXT, recency_at_ms INTEGER, first_user_message TEXT
            );
            CREATE TABLE projects (id TEXT, name TEXT, position INTEGER);
            CREATE TABLE project_roots (project_id TEXT, path TEXT);
            INSERT INTO projects VALUES ('fixture-project', 'Sensitive fixture project', 0);
            INSERT INTO project_roots VALUES ('fixture-project', '/fixture/project');
        """)
        self.history = sqlite3.connect(self.codex / "thread_history_1.sqlite")
        self.addCleanup(self.history.close)
        self.history.executescript("""
            CREATE TABLE thread_turns (
                thread_id TEXT, turn_id TEXT, status TEXT, completed_at INTEGER,
                first_user_item_id TEXT, final_agent_item_id TEXT, rollout_ordinal INTEGER
            );
            CREATE TABLE thread_items (
                thread_id TEXT, turn_id TEXT, item_id TEXT, rollout_ordinal INTEGER,
                created_at_ms INTEGER, item_json TEXT, item_type TEXT
            );
        """)

    def add_thread(self, thread="fixture-thread", account="fixture-account", user="fixture-user",
                   archived=0, cwd="/fixture/project"):
        with self.desktop:
            self.desktop.execute("""
                INSERT INTO threads VALUES (?, 'Fixture chat', 'fixture prompt', 'Codex Desktop',
                    'user', ?, ?, ?, 'vscode', NULL, NULL, NULL, NULL, ?, 'fixture-project', 0, 'fixture prompt')
            """, (thread, account, user, archived, cwd))

    def run_cli(self, expected, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            self.assertEqual(bootstrap.main(args), expected, stderr.getvalue())
        messages = stdout.getvalue() + stderr.getvalue()
        for value in ("fixture-thread", "fixture-account", "fixture-user", "Sensitive fixture project"):
            self.assertNotIn(value, messages)
        return messages

    def test_source_check_has_no_side_effects_and_cannot_write_unpaired(self):
        self.add_thread()
        with (
            patch("telegram_transport.OWNER_ID", 0),
            patch("telegram_transport.BOT_USERNAME", ""),
            patch("telegram_transport.subprocess.run") as run,
        ):
            self.run_cli(0, "--check")
            self.assertIn("unconfigured", self.run_cli(1))
            with self.assertRaisesRegex(RuntimeError, "unconfigured"):
                read_token()
        run.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_zero_sidebar_chats_can_be_retried_and_archived_owner_is_ignored(self):
        self.add_thread("archived-thread", "archived-account", archived=1)
        self.add_thread("unlisted-thread", "unlisted-account", cwd="/fixture/elsewhere")
        self.assertIn("sidebar", self.run_cli(1))
        self.assertFalse(self.state.exists())
        self.add_thread()
        self.run_cli(0)
        config = read_config(self.state)
        self.assertEqual(config["owner"], ["fixture-account", "fixture-user"])
        self.assertEqual(set(config["seed"]), {"fixture-thread"})
        with contextlib.closing(sqlite3.connect(self.queue_path)) as queue:
            row = queue.execute("SELECT value FROM settings WHERE key=?", (ACTIVATION_KEY,)).fetchone()
            self.assertEqual(json.loads(row[0])["after_id"], 0)
            for table in ("inbox", "outbox", "notifications"):
                self.assertIsNone(queue.execute(f"SELECT 1 FROM {table}").fetchone())

    def test_ambiguous_or_missing_owner_id_fails_closed(self):
        self.add_thread()
        self.add_thread("another-thread", "")
        self.assertIn("ambiguous", self.run_cli(1, "--check"))
        with self.desktop:
            self.desktop.execute("UPDATE threads SET creator_account_id='different-owner' WHERE id='another-thread'")
        self.assertIn("ambiguous", self.run_cli(1))
        self.assertFalse(self.state.exists())

    def test_unrecognized_history_schema_is_rejected_before_writes(self):
        self.add_thread()
        self.history.execute("DROP TABLE thread_items")
        self.assertIn("incompatible", self.run_cli(1))
        self.assertFalse(self.state.exists())

    def test_retry_after_queue_publication_preserves_activation_and_existing_work(self):
        self.add_thread()
        with patch.object(bootstrap, "save_config", side_effect=OSError("simulated interruption")):
            self.run_cli(1)
        self.assertFalse(self.saved.exists())
        queue_bytes = self.queue_path.read_bytes()
        self.run_cli(0, "--check")
        self.assertEqual(self.queue_path.read_bytes(), queue_bytes)
        self.run_cli(0)
        self.assertEqual(self.queue_path.read_bytes(), queue_bytes)
        with contextlib.closing(sqlite3.connect(self.queue_path)) as queue, queue:
            queue.execute("""
                INSERT INTO inbox(user_id,chat_id,telegram_message_id,thread_id,host_id,text)
                VALUES(?,?,1,'fixture-thread','local','existing task')
            """, (OWNER_ID, OWNER_ID))
        config_bytes = self.saved.read_bytes()
        queue_bytes = self.queue_path.read_bytes()
        with self.desktop:
            self.desktop.execute("DELETE FROM threads")
        self.run_cli(0)
        self.assertEqual(self.saved.read_bytes(), config_bytes)
        self.assertEqual(self.queue_path.read_bytes(), queue_bytes)

    def test_existing_work_without_binding_is_preserved_and_refused(self):
        self.add_thread()
        self.run_cli(0)
        self.saved.rename(self.state / "saved-alert-config")
        with contextlib.closing(sqlite3.connect(self.queue_path)) as queue, queue:
            queue.execute("INSERT INTO settings VALUES ('offset', '100')")
        queue_bytes = self.queue_path.read_bytes()
        self.assertIn("Restore", self.run_cli(1))
        self.assertEqual(self.queue_path.read_bytes(), queue_bytes)
        self.assertFalse(self.saved.exists())


class CodexCLIDiscoveryTests(unittest.TestCase):
    def test_known_bundle_cli_locations(self):
        for bundle, subpath in CODEX_CLI_PATHS:
            with self.subTest(bundle=bundle, subpath=subpath), tempfile.TemporaryDirectory() as directory:
                apps = Path(directory)
                executable = apps / bundle / subpath
                executable.parent.mkdir(parents=True)
                executable.touch()
                executable.chmod(0o700)
                self.assertEqual(locate_codex_cli(apps), executable)

    def test_untrusted_symlink_and_nonexecutable_bundle_path_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            apps = Path(directory) / "Applications"
            bundle, subpath = CODEX_CLI_PATHS[0]
            candidate = apps / bundle / subpath
            candidate.parent.mkdir(parents=True)
            candidate.touch(mode=0o600)
            with self.assertRaises(NativeError):
                locate_codex_cli(apps)
            outside = Path(directory) / "codex"
            outside.touch(mode=0o700)
            candidate.unlink()
            candidate.symlink_to(outside)
            with self.assertRaises(NativeError):
                locate_codex_cli(apps)
