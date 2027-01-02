"""Installer checks using a standalone fake Claude executable and temporary HOME."""

import importlib.util
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock


SOURCE = Path(__file__).resolve().parents[1]
PLUGIN = "ccask-bridge@ccask"
MANIFEST = "mods/ccask-bridge/.claude-plugin/plugin.json"
MODULE = "mods/ccask-bridge/hooks/register.ts"
VERSION = json.loads((SOURCE / MANIFEST).read_bytes())["version"]

FAKE_CLAUDE = """
    import json
    import os
    from pathlib import Path
    import sys

    home = Path.home()
    state_path = home / 'fake-claude.json'
    state = json.loads(state_path.read_bytes())
    args = sys.argv[1:]
    state['calls'].append(args)
    assert args[0] == 'plugin'
    if args == ['plugin', 'marketplace', 'list', '--json']:
        print(json.dumps(state['markets']))
    elif args == ['plugin', 'list', '--json']:
        if os.environ.get('FAKE_UNSUPPORTED_LIST'):
            print('simulated secret from another application', file=sys.stderr)
            raise SystemExit(2)
        print(json.dumps(state['plugins']))
    else:
        assert args[-2:] == ['--scope', 'user']
        settings_path = home / '.claude' / 'settings.json'
        settings = json.loads(settings_path.read_bytes()) if settings_path.exists() else {}
        if args[1:3] == ['marketplace', 'add']:
            market = Path(args[3])
            name = json.loads((market / '.claude-plugin/marketplace.json').read_bytes())['name']
            state['markets'].append({'name': name, 'source': 'directory', 'path': str(market)})
            settings.setdefault('extraKnownMarketplaces', {})[name] = {'source': str(market)}
        else:
            assert args[2] == 'ccask-bridge@ccask'
            row = next((row for row in state['plugins'] if row['id'] == args[2]
                        and row['scope'] == 'user'), None)
            if args[1] in ('install', 'update'):
                assert (row is None) == (args[1] == 'install')
                market = next(row for row in state['markets'] if row['name'] == 'ccask')
                version = json.loads((Path(market['path']) /
                                      'mods/ccask-bridge/.claude-plugin/plugin.json').read_bytes())['version']
                if row is None:
                    row = {'id': args[2], 'scope': 'user', 'enabled': True}
                    state['plugins'].append(row)
                row['version'] = version
            elif args[1] == 'enable':
                row['enabled'] = True
            else:
                raise AssertionError(args)
            settings.setdefault('enabledPlugins', {})[row['id']] = row['enabled']
        settings_path.write_text(json.dumps(settings))
    state_path.write_text(json.dumps(state))
"""


class SetupClaude(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name) / "test user's home"
        self.bin = self.home / "bin"
        self.bin.mkdir(parents=True)
        self.claude = self.home / ".claude"
        self.settings = self.claude / "settings.json"
        self.hooks = self.claude / "hooks"
        self.market = self.hooks / "ccask-marketplace"
        self.state_file = self.home / "fake-claude.json"
        self.initial_state = {"calls": [], "markets": [], "plugins": []}
        self.write_state(self.initial_state)

        fake = self.bin / "fake_cli.py"
        fake.write_text(textwrap.dedent(FAKE_CLAUDE))
        executable = self.bin / "claude"
        executable.write_text("#!/bin/sh\nexec " + shlex.join([sys.executable, "-B", str(fake)]) + ' "$@"\n')
        executable.chmod(0o700)

    def state(self):
        return json.loads(self.state_file.read_bytes())

    def write_state(self, state):
        self.state_file.write_text(json.dumps(state))

    def write_settings(self, settings):
        self.claude.mkdir(exist_ok=True)
        self.settings.write_text(json.dumps(settings))

    def run_setup(self, *args, ok=True, **extra_env):
        result = subprocess.run(
            [sys.executable, "-B", str(SOURCE / "setup_claude.py"), *args], cwd=self.home,
            env={"HOME": str(self.home), "PATH": str(self.bin), **extra_env},
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(result.returncode, 0 if ok else 1, (result.stdout, result.stderr))
        return result.stderr

    def test_check_uses_no_cli_or_config_and_creates_nothing(self):
        self.run_setup("--check")
        self.assertEqual(self.state(), self.initial_state)
        self.assertFalse(self.claude.exists())
        self.assertFalse((self.home / ".config").exists())

    def test_check_rejects_a_conflicting_configuration_override(self):
        err = self.run_setup("--check", ok=False, CCASK_CONFIG=str(self.home / "other.json"))
        self.assertIn("Unset CCASK_CONFIG", err)
        self.assertFalse(self.claude.exists())

    def test_fresh_setup_installs_plugin_and_private_files(self):
        self.run_setup()
        state = self.state()
        self.assertEqual(state["markets"], [{"name": "ccask", "source": "directory", "path": str(self.market)}])
        self.assertEqual(state["plugins"], [{"id": PLUGIN, "scope": "user", "enabled": True, "version": VERSION}])
        settings = json.loads(self.settings.read_bytes())
        self.assertEqual(settings["enabledPlugins"], {PLUGIN: True})
        self.assertEqual(set(settings["hooks"]), {"PreToolUse", "Stop", "Notification"})
        self.assertEqual(settings["hooks"]["PreToolUse"][0]["matcher"], "AskUserQuestion")
        for event, timeout in (("PreToolUse", 7300), ("Stop", 30), ("Notification", 30)):
            hook = settings["hooks"][event][0]["hooks"][0]
            self.assertEqual(shlex.split(hook["command"]), [sys.executable, "-B", str(self.hooks / "ccask.py")])
            self.assertEqual(hook["timeout"], timeout)
        self.assertIn("const PYTHON = " + json.dumps(sys.executable), (self.market / MODULE).read_text())
        self.assertIn("const INSTALL_HOME: string | undefined = " + json.dumps(str(self.home)),
                      (self.market / MODULE).read_text())
        self.assertFalse((self.market / "mods/ccask-bridge/tests").exists())
        self.assertFalse((self.home / ".config").exists())
        self.assertEqual(stat.S_IMODE(self.hooks.stat().st_mode), 0o700)
        for path in [self.settings, *self.hooks.glob("*.py"), self.market / MODULE]:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertIn(f"INSTALL_HOME = {str(self.home)!r}", (self.hooks / "ccask_common.py").read_text())
        for name in ("ccask.py", "ccask_away.py", "ccask_listen.py", "ccask_send.py", "telegram_content.py"):
            self.assertEqual((self.hooks / name).read_bytes(), (SOURCE / name).read_bytes())
        self.assertEqual((self.hooks / "telegram_files.py").read_bytes(),
                         (SOURCE.parent / "telegram_files.py").read_bytes())

    def test_preserves_unmanaged_transfer_module(self):
        self.hooks.mkdir(parents=True)
        module = self.hooks / "telegram_files.py"
        module.write_bytes(b"# A module from another integration\n")
        error = self.run_setup("--check", ok=False)
        self.assertIn("unmanaged telegram_files.py", error)
        self.assertIn("unmanaged telegram_files.py", self.run_setup(ok=False))
        self.assertEqual(module.read_bytes(), b"# A module from another integration\n")
        self.assertEqual(self.state(), self.initial_state)

    def test_updates_managed_transfer_module_with_windows_line_endings(self):
        self.hooks.mkdir(parents=True)
        module = self.hooks / "telegram_files.py"
        module.write_bytes(b"# Managed by agent-telegram-bridges.\r\n# Previous version\r\n")
        self.run_setup()
        self.assertEqual(module.read_bytes(), (SOURCE.parent / "telegram_files.py").read_bytes())

    def test_upgrade_merges_old_hooks_preserves_other_settings_and_is_idempotent(self):
        third_party = {"type": "command", "command": "python3 /sample/plugin/ccask.py"}
        legacy = {"type": "command", "command": shlex.join(["python3", str(self.hooks / "ccask.py")])}
        initial = {"permissions": {"deny": ["Read(/sample/private/**)"]},
                   "enabledPlugins": {"unrelated@sample": True},
                   "hooks": {"PreToolUse": [{"matcher": "AskUserQuestion", "hooks": [legacy, third_party, legacy]}],
                             "Stop": [{"hooks": [legacy]}], "SessionStart": [{"hooks": [third_party]}]}}
        self.write_settings(initial)
        before = self.settings.read_bytes()
        third_market = {"name": "sample", "source": "directory", "path": "/sample/market"}
        third_plugin = {"id": "unrelated@sample", "scope": "user", "enabled": True}
        self.write_state({
            "calls": [],
            "markets": [third_market, {"name": "ccask", "source": "directory", "path": str(self.market)}],
            "plugins": [third_plugin, {"id": PLUGIN, "scope": "user", "enabled": False, "version": "0.1.0"}],
        })
        self.run_setup()
        settings = json.loads(self.settings.read_bytes())
        self.assertEqual(settings["permissions"], initial["permissions"])
        self.assertEqual(settings["hooks"]["SessionStart"], initial["hooks"]["SessionStart"])
        self.assertEqual(settings["hooks"]["PreToolUse"][0], {"matcher": "AskUserQuestion", "hooks": [third_party]})
        self.assertEqual(len(settings["hooks"]["PreToolUse"]), 2)
        self.assertEqual(len(settings["hooks"]["Stop"]), 1)
        self.assertEqual(settings["enabledPlugins"], {"unrelated@sample": True, PLUGIN: True})
        state = self.state()
        self.assertEqual(state["markets"][0], third_market)
        self.assertEqual(state["plugins"][0], third_plugin)
        self.assertIn(["plugin", "update", PLUGIN, "--scope", "user"], state["calls"])
        self.assertIn(["plugin", "enable", PLUGIN, "--scope", "user"], state["calls"])
        [backup] = self.claude.glob("settings.json.bak-ccask-*")
        self.assertEqual(backup.read_bytes(), before)
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
        after = self.settings.read_bytes()

        self.run_setup()
        self.assertEqual(self.settings.read_bytes(), after)
        self.assertEqual(list(self.claude.glob("settings.json.bak-ccask-*")), [backup])
        self.assertEqual(self.state()["calls"][len(state["calls"]):],
                         [["plugin", "marketplace", "list", "--json"], ["plugin", "list", "--json"]])

    def test_conflicting_marketplace_is_preserved(self):
        markets = [{"name": "ccask", "source": "directory", "path": "/sample/other-market"}]
        self.write_state(dict(self.initial_state, markets=markets))
        err = self.run_setup(ok=False)
        self.assertIn("marketplace already points somewhere other", err)
        self.assertFalse(self.market.exists())
        self.assertFalse(self.settings.exists())
        self.assertEqual(self.state()["markets"], markets)
        self.assertEqual(self.state()["calls"], [["plugin", "marketplace", "list", "--json"]])

    def test_check_rejects_invalid_settings_without_mutation(self):
        for settings in ({"hooks": {"Stop": [{}, {"hooks": "invalid"}]}}, {"disableAllHooks": True}):
            with self.subTest(settings=settings):
                self.write_settings(settings)
                before = self.settings.read_bytes()
                self.run_setup("--check", ok=False)
                self.assertEqual(self.settings.read_bytes(), before)
                self.assertEqual(self.state(), self.initial_state)
                self.assertFalse(self.hooks.exists())

    def test_cli_errors_do_not_expose_cli_output(self):
        err = self.run_setup(ok=False, FAKE_UNSUPPORTED_LIST="1")
        self.assertIn("support user-scoped plugins", err)
        self.assertNotIn("simulated secret", err)
        self.assertFalse(self.market.exists())

    def test_settings_changed_during_staging_are_preserved(self):
        spec = importlib.util.spec_from_file_location("setup_claude", SOURCE / "setup_claude.py")
        setup = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(setup)
        self.write_settings({"permissions": {"deny": []}})
        previous = self.settings.read_bytes()
        updated = b'{"permissions":{"deny":["Read(/sample/private/**)"]}}'
        mkstemp = tempfile.mkstemp

        def concurrent_save(*args, **kwargs):
            temp = mkstemp(*args, **kwargs)
            self.settings.write_bytes(updated)
            return temp

        with mock.patch.object(setup.tempfile, "mkstemp", side_effect=concurrent_save):
            with self.assertRaisesRegex(setup.SetupError, "settings changed during setup"):
                setup.atomic_write(self.settings, b'{"hooks":{}}', previous=previous)
        self.assertEqual(self.settings.read_bytes(), updated)
        self.assertEqual(list(self.claude.iterdir()), [self.settings])

    def test_installed_scripts_use_only_the_paired_home_and_credentials(self):
        self.run_setup()
        home = self.home
        config = home / ".config/ccask/config.json"
        pairing = home / ".config/agent-telegram-bridges/identities.json"
        foreign_home = home / "foreign"
        foreign_config = foreign_home / ".config/ccask/config.json"

        def private_file(path, value):
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_text(json.dumps(value))
            path.chmod(0o600)

        own_config = {"bot_token": "17:sample_install", "chat_id": 42, "auto_away_idle_min": 0}
        private_file(pairing, {"claude": {"bot_id": 17, "owner_id": 42, "username": "SampleBridgeBot",
                                         "stage": "managed"}})
        private_file(config, own_config)
        private_file(foreign_config, {"bot_token": "23:sample_foreign", "chat_id": 99})
        env = {"HOME": str(foreign_home), "CCASK_CONFIG": str(foreign_config)}
        away = subprocess.run([sys.executable, "-B", str(self.hooks / "ccask_away.py"), "on", "5"],
                              cwd=foreign_home, env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(away.returncode, 0, away.stderr)
        self.assertTrue((self.hooks / ".ccask-away").is_file())
        self.assertFalse((foreign_home / ".claude").exists())

        probe = textwrap.dedent("""
            import io
            from pathlib import Path
            import sys
            from unittest import mock

            hooks = Path(sys.argv[1])
            sys.path.insert(0, str(hooks))
            import ccask_common as common
            import ccask_send as sender
            import ccask_listen as listener

            assert common.shared_lock_path() == hooks / '.ccask.lock'
            assert common.config_path() == hooks.parents[1] / '.config/ccask/config.json'
            response = {'ok': True, 'result': {'message_id': 1}}
            with mock.patch.object(common, 'call', return_value=response) as telegram, \
                    mock.patch.object(listener, 'serve') as serve, \
                    mock.patch.object(listener, 'run', return_value=None):
                send = sender.main(['--project', 'sample'], stdin=io.StringIO('hello'))
                poll = listener.main(['--daemon'], out=io.StringIO())
                if sys.argv[2] == 'reject':
                    assert send != 0 and poll != 0
                    telegram.assert_not_called()
                    serve.assert_not_called()
                else:
                    assert send == poll == 0
                    token, method, payload, _ = telegram.call_args.args
                    assert token == '17:sample_install' and method == 'sendMessage' and payload['chat_id'] == '42'
                    serve.assert_called_once_with('17:sample_install', '42')
        """)

        def run_probe(expect):
            res = subprocess.run([sys.executable, "-B", "-c", probe, str(self.hooks), expect], cwd=foreign_home,
                                 env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertNotIn("sample_foreign", res.stderr)

        run_probe("accept")
        for config_change in ({"chat_id": 99}, {"bot_token": "23:sample_foreign"}):
            private_file(config, dict(own_config, **config_change))
            run_probe("reject")
        private_file(config, own_config)
        pairing.chmod(0o644)
        run_probe("reject")

    def test_unsafe_session_names_are_hidden_without_changing_identity(self):
        self.run_setup()
        probe = textwrap.dedent("""
            import sys
            import time
            sys.path.insert(0, sys.argv[1])
            import ccask_common as common
            import ccask_listen as listener

            key = 's-01234567'
            project = 'token=sample_private'
            title = 'É' * 90 + ' /private/tmp/sample'
            common.write_json(common.sessions_dir() / '01234567.json', {
                'key': key, 'title': title, 'project': project, 'heartbeat': time.time(),
            })
            session = common.sessions()[key]
            assert session['project'] == project
            assert listener.label(session) == key
        """)
        result = subprocess.run([sys.executable, "-B", "-c", probe, str(self.hooks)], cwd=self.home,
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
