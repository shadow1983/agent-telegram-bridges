"""Exercise the Windows Claude setup and runtime without Claude or Telegram services."""

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
import urllib.request

from fake_telegram import CHAT, PROJECT, TOKEN, FakeTelegram
from test_ccask_characterization import QUESTION, ask_event, nonce_of, run_ccask

import ccask_common as common
import ccask_listen as listener
import ccask_send as sender
import setup_claude as setup


@unittest.skipUnless(os.name == "nt", "Requires native Windows")
class WindowsClaude(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name) / "Owner's Test Home"
        self.home.mkdir()
        self.claude = self.home / ".claude"
        self.hooks = self.claude / "hooks"
        self.settings = self.claude / "settings.json"
        self.executable = self.home / "Claude Bin" / "claude.exe"
        self.executable.parent.mkdir()
        self.executable.touch()
        env = dict(os.environ, USERPROFILE=str(self.home), PATH=str(self.executable.parent))
        env.pop("CLAUDE_CONFIG_DIR", None)
        env.pop("CCASK_CONFIG", None)
        self.enterContext(mock.patch.dict(os.environ, env, clear=True))

        self.stdout = io.StringIO()
        self.stderr = io.StringIO()
        self.enterContext(contextlib.redirect_stdout(self.stdout))
        self.enterContext(contextlib.redirect_stderr(self.stderr))
        self.telegram = FakeTelegram()
        self.enterContext(mock.patch.object(urllib.request, "urlopen", self.telegram.urlopen))

    def tearDown(self):
        self.assertFalse(TOKEN in self.stdout.getvalue(), "The synthetic credential appeared on stdout")
        self.assertFalse(TOKEN in self.stderr.getvalue(), "The synthetic credential appeared on stderr")

    def run_setup(self, *args, cli=None):
        with mock.patch.object(setup.subprocess, "run", side_effect=cli) as run:
            result = setup.main(args)
        return result, run

    def install_fixture(self):
        self.win.private_dir(self.claude)
        other = {"type": "command", "command": "user-script", "args": ["user argument"]}
        settings = {"hooks": {"Notification": [{"matcher": "permission_prompt", "hooks": [other]}]}}
        self.write_private(self.settings, settings)
        markets, plugins = [], []

        def fake_cli(command, *, cwd, **kwargs):
            self.assertEqual((command[0], command[1], cwd), (str(self.executable), "plugin", self.home))
            self.assertNotIn("shell", kwargs)
            args = command[2:]
            if args == ("marketplace", "list", "--json"):
                result = markets
            elif args == ("list", "--json"):
                result = plugins
            elif args[:2] == ("marketplace", "add"):
                self.assertEqual(args[2:], (str(self.hooks / "ccask-marketplace"), "--scope", "user"))
                markets.append({"name": "ccask", "source": "directory", "path": args[2]})
                result = None
            elif args == ("install", setup.PLUGIN_ID, "--scope", "user"):
                version = json.loads((PROJECT / setup.MANIFEST).read_bytes())["version"]
                plugins.append({"id": setup.PLUGIN_ID, "scope": "user", "enabled": True, "version": version})
                result = None
            else:
                self.fail(f"Unexpected fake CLI call: {args}")
            return subprocess.CompletedProcess(command, 0, json.dumps(result).encode(), b"")

        for _ in range(2):
            result, _ = self.run_setup(cli=fake_cli)
            self.assertEqual(result, 0, self.stderr.getvalue())
        expected = json.loads(self.settings.read_bytes())
        self.assertEqual(expected["hooks"]["Notification"][0], settings["hooks"]["Notification"][0])
        for kind, timeout in setup.EVENTS.items():
            groups = expected["hooks"][kind]
            self.assertEqual(len(groups), 2 if kind == "Notification" else 1)
            command, = groups[-1]["hooks"]
            self.assertEqual(command, {"type": "command", "command": sys.executable,
                                       "args": ["-X", "utf8", "-B", str(self.hooks / "ccask.py")],
                                       "timeout": timeout})
        for script in ("ccask_files.py", "winbridge.py", "ccask.py"):
            self.win.verify_private(self.hooks / script)
        backup, = self.claude.glob("settings.json.bak-ccask-*")
        self.win.verify_private(backup)
        self.assertEqual(json.loads(backup.read_bytes()), settings)

    @property
    def win(self):
        return common.fcntl

    def write_private(self, path, value):
        previous = path.read_bytes() if path.exists() else None
        self.win.write_file(path, json.dumps(value, ensure_ascii=False).encode(), previous=previous)

    def pair_fixture(self):
        config = self.home / ".config" / "ccask" / "config.json"
        identities = self.home / ".config" / "agent-telegram-bridges" / "identities.json"
        self.write_private(config, {"chat_id": CHAT, "auto_away_idle_min": 0, "wait_timeout_sec": 1})
        self.write_private(identities, {"claude": {"stage": "managed", "bot_id": 123456, "owner_id": CHAT}})
        self.win.private_dir(self.hooks)
        self.enterContext(mock.patch.object(common, "INSTALL_HOME", str(self.home)))
        return config

    def test_check_is_read_only_and_rejects_batch_shims(self):
        result, calls = self.run_setup("--check")
        self.assertEqual(result, 0, self.stderr.getvalue())
        calls.assert_not_called()
        self.assertFalse(self.claude.exists())
        self.assertFalse((self.home / ".config").exists())
        shims = self.home / "Batch Shims"
        shims.mkdir()
        (shims / "claude.cmd").touch()
        with mock.patch.dict(os.environ, {"PATH": str(shims)}):
            result, calls = self.run_setup("--check")
        self.assertEqual(result, 1)
        calls.assert_not_called()
        self.assertFalse(self.claude.exists())

    def test_install_ignores_the_working_directory_and_relative_path_entries(self):
        workspace = self.home / "Workspace"
        relative_bin = workspace / "bin"
        relative_bin.mkdir(parents=True)
        (workspace / "claude.exe").touch()
        (relative_bin / "claude.exe").touch()

        path = os.pathsep.join(("", ".", "bin"))
        with contextlib.chdir(workspace), mock.patch.dict(os.environ, {"PATH": path}):
            result, calls = self.run_setup(cli=AssertionError("Setup must not invoke either unrelated executable"))
        self.assertEqual(result, 1)
        self.assertIn("Install native Claude Code", self.stderr.getvalue())
        calls.assert_not_called()
        self.assertFalse(self.claude.exists())

    def test_installed_helpers_pin_home_and_limit_file_operations(self):
        self.install_fixture()
        config = self.pair_fixture()
        state = config.parent
        folder = state / "outbox"
        temp = folder / "reply's file.tmp"
        reply = folder / "reply's file.json"
        env = dict(os.environ, USERPROFILE=str(self.home.parent), CCASK_CONFIG=str(self.home / "foreign.json"))

        def files(*parts):
            return subprocess.run([sys.executable, "-X", "utf8", "-B", str(self.hooks / "ccask_files.py"),
                                   *map(str, parts)], cwd=self.home.parent, env=env, capture_output=True,
                                  encoding="utf-8", timeout=10)

        result = files("mkdir", folder)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.win.verify_private(folder)
        temp.write_text("München 🚍", encoding="utf-8")
        result = files("rename", temp, reply)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(reply.read_text(encoding="utf-8"), "München 🚍")
        for bad in (config, folder / ".." / "config.json", folder / "file. ", folder / "NUL.txt"):
            self.assertNotEqual(files("remove", bad).returncode, 0)
        self.assertTrue(config.exists())
        result = files("remove", reply)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(reply.exists())
        self.assertFalse((self.home.parent / ".config" / "ccask").exists())

    def test_paired_identity_checks_and_hook_lock_lifetime(self):
        config = self.pair_fixture()
        token = self.enterContext(mock.patch.object(self.win, "read_token", return_value=TOKEN))
        away = self.hooks / ".ccask-away"
        question = ask_event([QUESTION], cwd=str(self.home / "Café Project"))
        self.assertEqual(run_ccask(question), ("", 0))  # Terminal while the owner is present.
        self.assertEqual(self.telegram.calls, [])
        away.write_text(str(time.time() + 60), encoding="utf-8")

        def tap(payload):
            if "reply_markup" in payload:
                self.telegram.add_callback(nonce_of(payload) + ":1")
        self.telegram.on_send = tap

        for phrase in ("Choose a café?", "Choose a résumé?"):
            event = ask_event([dict(QUESTION, question=phrase)], cwd=question["cwd"])
            out, code = run_ccask(event)
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["hookSpecificOutput"]["updatedInput"]["answers"], {phrase: "Second"})
            self.assertFalse(TOKEN in out, "The synthetic credential appeared in hook output")
            fd = common.open_lock(common.shared_lock_path())
            try:
                self.assertTrue(common.try_lock(fd))  # Released after the previous hook call.
            finally:
                os.close(fd)

        mirrored = {"hook_event_name": "Stop", "cwd": question["cwd"], "prompt_id": "reply-1",
                    "session_id": "ab12cd34-test", "last_assistant_message": "Café review complete."}
        self.assertEqual(run_ccask(mirrored), ("", 0))
        self.assertIn("Café review complete.", self.telegram.sent[-1]["text"])
        self.assertEqual(self.telegram.sent[-1]["chat_id"], str(CHAT))
        self.assertIn(str(self.telegram.last_sent_message_id), common.read_json(common.sent_map_path(), {}))
        token.assert_called_with("claude", home=self.home)
        calls = list(self.telegram.calls)

        for invalid in ({"chat_id": CHAT + 1}, {"chat_id": CHAT, "bot_token": TOKEN}):
            self.write_private(config, invalid)
            self.assertEqual(run_ccask(question), ("", 0))
            self.assertEqual(self.telegram.calls, calls)

    def test_listener_and_outbox_round_trip_utf8_and_process_identity(self):
        self.pair_fixture()
        self.enterContext(mock.patch.object(self.win, "read_token", return_value=TOKEN))
        pid = os.getpid()
        with mock.patch.object(os, "kill", side_effect=AssertionError("Must not signal a Windows process")):
            self.assertIsNotNone(common.proc_start(pid))
            self.assertTrue(common.registration_live({"pid": pid, "start": common.proc_start(pid)}))
            self.assertFalse(common.registration_live({"pid": pid, "start": "different start"}))
            self.assertFalse(common.registration_live({"pid": -1, "start": None}))

        project = common.safe_project("NUL.txt.")
        self.assertEqual(project, "_NUL.txt")
        item = {"update_id": 100, "message_id": 99, "date": time.time(), "text": "München 🚍"}
        listener.put_inbox(project, item)
        received, dropped = listener.take_inbox(project)
        self.assertEqual((received, dropped), (dict(item, project=project), 0))

        outbox = common.outbox_dir() / "reply.json"
        common.write_json(outbox, {"key": "s-ab12cd34", "title": "München", "text": "Ready 🚍",
                                   "reply_to": item["message_id"], "silent": True})
        self.assertEqual(sender.main(["--outbox", str(outbox)]), sender.SENT)
        self.assertFalse(outbox.exists())
        self.assertIn("Ready 🚍", self.telegram.sent[-1]["text"])
        self.assertTrue(self.telegram.sent[-1]["disable_notification"])
        self.assertEqual(self.telegram.sent[-1]["reply_parameters"]["message_id"], 99)

    def test_idle_uses_session_ticks_across_wraparound(self):
        with mock.patch.object(self.win.win32api, "GetTickCount", return_value=1000), \
                mock.patch.object(self.win.win32api, "GetLastInputInfo", return_value=0xFFFFFC18):
            self.assertEqual(common.idle_seconds("unused"), 2.0)
        with mock.patch.object(self.win.win32api, "GetLastInputInfo", side_effect=OSError):
            self.assertIsNone(common.idle_seconds("unused"))
