"""Exercise Windows setup with local desktop fixtures and a fake Telegram bot API."""

from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

if sys.platform == "win32":
    import install
    import win_jobs
    import winbridge
    from ccask import setup_claude
    from test_installer import FakeTelegram, NONCE, OWNER, TOKENS, challenge


class LocalJobs:
    """Keep the installer away from real bridge task names."""

    def __init__(self):
        self.tasks = {}

    def get(self, label, runtime, script, args, *, managed):
        entry = self.tasks.get(label)
        if entry is not None and (not managed or entry[:3] != (runtime, script, args)):
            raise win_jobs.JobError(f"Windows task {label} already exists and does not match the managed bridge.")
        return entry

    def state(self, label, runtime, script, args, *, managed):
        entry = self.get(label, runtime, script, args, managed=managed)
        return entry[3] if entry else None

    def install(self, label, runtime, script, args):
        self.get(label, runtime, script, args, managed=True)
        if not (runtime / script).is_file():
            raise AssertionError("Missing installed task script.")
        self.tasks[label] = (runtime, script, args, "running")

    def stop(self, label, runtime, script, args):
        if self.get(label, runtime, script, args, managed=True):
            self.tasks[label] = (runtime, script, args, "stopped")


@unittest.skipUnless(sys.platform == "win32", "requires native Windows setup")
class WindowsInstallerTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="bridge-ci-")))
        self.home = directory / "Café Test User"
        self.home.mkdir()
        self.enterContext(mock.patch.dict(os.environ, {
            "USERPROFILE": str(self.home), "HOME": str(self.home),
            "LOCALAPPDATA": str(self.home / "AppData/Local"),
            "APPDATA": str(self.home / "AppData/Roaming"),
            "CCASK_CONFIG": "", "CLAUDE_CONFIG_DIR": "",
        }))
        self.assertEqual(Path.home(), self.home)
        self.setup = install.Installer(self.home)
        self.jobs = LocalJobs()
        self.telegram = FakeTelegram()
        self.enterContext(mock.patch.object(win_jobs, "Scheduler", return_value=self.jobs))
        self.enterContext(mock.patch.object(install, "telegram", self.telegram))
        self.enterContext(mock.patch.object(install, "ask_token", TOKENS.__getitem__))
        self.enterContext(mock.patch.object(install.secrets, "token_urlsafe", return_value=NONCE))
        self.enterContext(mock.patch.object(install.http.client, "HTTPSConnection",
                                           side_effect=AssertionError("No real Telegram traffic allowed.")))
        self.enterContext(mock.patch.object(install, "command", side_effect=self.run_setup_helper))
        self.market_path = None
        self.plugin_registered = False
        self.plugin_changes = []
        claude = directory / "claude.exe"
        claude.touch()
        self.enterContext(mock.patch.dict(os.environ, {"PATH": str(claude.parent)}))
        self.enterContext(mock.patch.object(setup_claude, "run_claude", side_effect=self.claude_command))

    def claude_command(self, executable, home, *args, listing=False):
        self.assertEqual(home, self.home)
        if args == ("marketplace", "list", "--json") and listing:
            return [{"name": setup_claude.MARKET_NAME, "path": self.market_path}] if self.market_path else []
        if args == ("list", "--json") and listing:
            return [{"id": setup_claude.PLUGIN_ID, "scope": "user", "enabled": True}] if self.plugin_registered else []
        self.assertEqual(args[-2:], ("--scope", "user"))
        self.plugin_changes.append(args[:-2])
        if args[:2] == ("marketplace", "add"):
            self.market_path = args[2]
        elif args[:2] == ("install", setup_claude.PLUGIN_ID):
            self.plugin_registered = True
        else:
            self.fail("Unexpected synthetic Claude plugin command.")

    def child(self, code, *args):
        return subprocess.run([sys.executable, "-I", "-X", "utf8", "-B", "-c", code, *map(str, args)],
                              cwd=self.home, capture_output=True, encoding="utf-8", timeout=30)

    def run_setup_helper(self, argv, *, timeout):
        index = 1 + len(win_jobs.python_flags())
        script, *args = argv[index:]
        if Path(script) == install.ROOT / "ccask/setup_claude.py":
            stdout, stderr = io.StringIO(), io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                status = setup_claude.main(args)
            return subprocess.CompletedProcess(argv, status, stdout.getvalue(), stderr.getvalue())
        self.assertIn(Path(script), (install.ROOT / "codex/bootstrap.py", self.setup.runtime("codex") / "bootstrap.py"))
        return self.child("""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]).parent))
import bootstrap
bootstrap.locate_codex_cli = lambda: None
raise SystemExit(bootstrap.main(sys.argv[2:]))
""", script, *args)

    def run_setup(self, status, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            result = install.main(args)
        output = stdout.getvalue() + stderr.getvalue()
        self.assertFalse(any(token in output for token in TOKENS.values()), "Setup exposed a synthetic token.")
        self.assertEqual(result, status, output)
        return output

    def seed_codex_desktop(self):
        desktop = self.home / ".codex"
        desktop.mkdir()
        with closing(sqlite3.connect(desktop / "state_5.sqlite")) as db, db:
            db.executescript("""
                CREATE TABLE threads (
                    id TEXT, name TEXT, preview TEXT, originator TEXT, thread_source TEXT,
                    creator_account_id TEXT, creator_user_id TEXT, archived INTEGER, source TEXT,
                    attached_thread_parent_id TEXT, agent_path TEXT, agent_nickname TEXT, agent_role TEXT,
                    cwd TEXT, project_id TEXT, recency_at_ms INTEGER, first_user_message TEXT
                );
                CREATE TABLE projects (id TEXT, name TEXT, position INTEGER);
                CREATE TABLE project_roots (project_id TEXT, path TEXT);
                INSERT INTO projects VALUES ('fixture-project', 'Fixture project', 0);
            """)
            root = str(self.home / "Café Test Project")
            db.execute("INSERT INTO project_roots VALUES ('fixture-project', ?)", (root,))
            db.execute("""
                INSERT INTO threads VALUES ('fixture-chat', 'Fixture chat', 'Fixture preview', 'Codex Desktop', 'user',
                    'fixture-account', 'fixture-user', 0, 'vscode', NULL, NULL, NULL, NULL, ?,
                    'fixture-project', 0, 'Fixture request')
            """, (root,))
        with closing(sqlite3.connect(desktop / "thread_history_1.sqlite")) as db, db:
            db.executescript("""
                CREATE TABLE thread_turns (
                    thread_id TEXT, turn_id TEXT, status TEXT, completed_at INTEGER,
                    first_user_item_id TEXT, final_agent_item_id TEXT, rollout_ordinal INTEGER
                );
                CREATE TABLE thread_items (
                    thread_id TEXT, turn_id TEXT, item_id TEXT, rollout_ordinal INTEGER,
                    created_at_ms INTEGER, item_json TEXT, item_type TEXT
                );
            """)

    def test_setup_lifecycle_and_installed_entry_points(self):
        self.seed_codex_desktop()
        settings_path = self.home / ".claude/settings.json"
        claude_hook = {"matcher": "Unrelated", "hooks": [{"type": "command", "command": "external.exe"}]}
        claude_settings = {"custom": {"label": "Café"}, "hooks": {"PreToolUse": [claude_hook]}}
        anti_settings = {"custom": {"value": 42}, "sidecars": {"another-sidecar": {"enabled": True}}}
        for path, settings in ((settings_path, claude_settings), (self.setup.anti_config, anti_settings)):
            winbridge.write_file(path, install.json_bytes(settings))
        original_paths = set(self.home.rglob("*"))
        self.assertIn("pairing required", self.run_setup(0, "check"))
        self.assertIn("not installed", self.run_setup(0, "status"))
        self.assertEqual(set(self.home.rglob("*")), original_paths)
        self.assertFalse(self.telegram.calls)

        self.run_setup(0, "pair")
        pair_calls = self.telegram.calls.copy()
        self.run_setup(0, "pair")
        self.assertEqual(self.telegram.calls, pair_calls)
        self.assertEqual(sum("offset" in params for _, _, params in pair_calls), 3)
        config = json.loads(self.setup.claude_config.read_bytes())
        self.assertEqual(config["chat_id"], OWNER)
        self.assertNotIn("bot_token", config)

        self.run_setup(0, "install")
        self.assertIn("configured and enabled", self.run_setup(0, "status"))
        self.assertIn("com.codex.telegram-bridge: running", self.run_setup(0, "status"))
        self.assertEqual(len(self.jobs.tasks), 3)
        settings = json.loads(settings_path.read_bytes())
        self.assertEqual(settings["custom"], claude_settings["custom"])
        self.assertEqual(settings["hooks"]["PreToolUse"][0], claude_hook)
        for event in setup_claude.EVENTS:
            command, = settings["hooks"][event][-1]["hooks"]
            self.assertEqual(Path(command["command"]), Path(sys.executable))
            self.assertEqual(command["args"], ["-X", "utf8", "-B", str(self.setup.runtime("claude") / "ccask.py")])
        market = self.setup.runtime("claude") / "ccask-marketplace"
        for entry in setup_claude.MARKET_FILES:
            self.assertTrue((market / entry).is_file(), str(entry))
        sidecar = json.loads(self.setup.sidecar.read_bytes())
        self.assertEqual(Path(sidecar["command"]), Path(sys.executable))
        self.assertEqual(sidecar["args"], [*win_jobs.python_flags(), str(self.setup.runtime("antigravity") / "bridge.py")])
        self.check_installed_imports()

        stable_files = (self.setup.identity_file, self.setup.claude_config, settings_path, self.setup.sidecar,
                        self.setup.anti_config, *(winbridge.token_path(agent) for agent in install.AGENTS))
        before = {path: (path.stat().st_mtime_ns, path.read_bytes()) for path in stable_files}
        self.assertFalse(any(token.encode("ascii") in data for _, data in before.values() for token in TOKENS.values()),
                         "Setup persisted a synthetic token in plaintext.")
        self.run_setup(0, "install")
        for path, (timestamp, data) in before.items():
            self.assertTrue((path.stat().st_mtime_ns, path.read_bytes()) == (timestamp, data),
                            f"Repeated setup changed {path.name}.")
        self.assertEqual(len(self.plugin_changes), 2)

        edited = json.loads(self.setup.anti_config.read_bytes())
        edited["sidecars"]["telegram-bridge"]["custom_option"] = "preserve"
        winbridge.write_file(self.setup.anti_config, install.json_bytes(edited), previous=before[self.setup.anti_config][1])
        self.run_setup(0, "stop")
        output = self.run_setup(0, "status")
        self.assertIn("com.codex.telegram-bridge: stopped", output)
        self.assertIn("disabled or incomplete", output)
        self.run_setup(0, "stop")
        stopped = json.loads(self.setup.anti_config.read_bytes())
        self.assertEqual(stopped["sidecars"]["telegram-bridge"], {"enabled": False, "custom_option": "preserve"})
        self.run_setup(0, "install")
        self.assertEqual(json.loads(self.setup.anti_config.read_bytes()), edited)
        self.assertEqual(edited["sidecars"]["another-sidecar"], anti_settings["sidecars"]["another-sidecar"])
        self.assertEqual(self.telegram.calls, pair_calls)

    def check_installed_imports(self):
        for agent, modules in {
            "codex": ("bootstrap", "native_bridge", "native_events"),
            "claude": ("ccask", "ccask_files", "ccask_listen"),
            "antigravity": ("bridge", "store"),
        }.items():
            with self.subTest(agent=agent):
                result = self.child("""
import importlib
from pathlib import Path
import sys
runtime, agent, bot_id, owner, *modules = sys.argv[1:]
sys.path.insert(0, runtime)
for name in [*modules, "telegram_files", "winbridge"]:
    module = importlib.import_module(name)
    assert Path(module.__file__).parent == Path(runtime), "Module did not load from the installed runtime"
if agent == "claude":
    import ccask_common
    assert ccask_common.bridge_home() == Path.home()
    token, actual_owner = ccask_common.load_config()
else:
    import telegram_transport
    actual_owner = telegram_transport.OWNER_ID
    token = telegram_transport.read_token()
assert str(actual_owner) == owner, "Installed Telegram owner differs"
assert token.partition(":")[0] == bot_id, "Installed DPAPI credential differs"
""", self.setup.runtime(agent), agent, TOKENS[agent].partition(":")[0], OWNER, *modules)
                output = result.stdout + result.stderr
                self.assertFalse(any(token in output for token in TOKENS.values()), "Runtime exposed a synthetic token.")
                self.assertEqual(result.returncode, 0, output)

    def test_unmanaged_destinations_and_foreign_pairing_are_preserved(self):
        label, script = install.JOBS["codex"][0]
        self.jobs.tasks[label] = (self.home / "Unrelated", script, [], "running")
        self.assertIn("does not match", self.run_setup(1, "pair", "codex"))
        self.run_setup(0, "stop", "codex")
        self.assertEqual(self.jobs.tasks[label][3], "running")
        del self.jobs.tasks[label]
        winbridge.save_token("antigravity", TOKENS["antigravity"], self.home)
        credential = winbridge.token_path("antigravity", self.home)
        original = credential.read_bytes()
        self.assertIn("unmanaged", self.run_setup(1, "pair", "antigravity"))
        self.assertTrue(credential.read_bytes() == original, "Unmanaged credential was modified.")
        self.assertFalse(self.telegram.calls)

        self.run_setup(0, "pair", "claude")
        self.telegram.calls.clear()
        self.telegram.reply = [challenge(sender=OWNER + 1)]
        self.assertIn("same Telegram account", self.run_setup(1, "pair", "codex"))
        self.assertFalse(any("offset" in params for _, _, params in self.telegram.calls))
        self.assertEqual(set(json.loads(self.setup.identity_file.read_bytes())), {"claude"})
        self.assertFalse(winbridge.token_path("codex", self.home).exists())

    def test_bogus_credentials_prevent_install(self):
        self.telegram.bot_id_override = 9999
        self.assertIn("valid bot identity", self.run_setup(1, "pair", "codex"))
        self.assertFalse(self.setup.identity_file.exists())
        self.telegram.bot_id_override = None
        self.run_setup(0, "pair", "codex")
        path = winbridge.token_path("codex", self.home)
        path.unlink()
        winbridge.save_token("codex", TOKENS["antigravity"], self.home)
        self.assertIn("does not match its paired bot", self.run_setup(1, "install", "codex"))
        self.assertFalse(self.setup.runtime("codex").exists())
        self.assertFalse(self.jobs.tasks)
