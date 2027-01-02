import contextlib
import io
import json
from pathlib import Path
import plistlib
import shlex
import subprocess
import tempfile
import unittest
from unittest import mock

import install


OWNER = 1001
NONCE = "fake-pairing-challenge"
TOKENS = {"codex": "101:synthetic-codex", "claude": "102:synthetic-claude",
          "antigravity": "103:synthetic-antigravity"}


def challenge(*, sender=OWNER, chat_type="private", text=f"/start {NONCE}", **extra):
    return {"update_id": 123, "message": {"text": text, "from": {"id": sender, "is_bot": False},
                                          "chat": {"id": sender, "type": chat_type}, **extra}}


class FakeCommands:
    def __init__(self):
        self.calls = []
        self.keychain = {}
        self.loaded = {}
        self.inactive = set()
        self.disabled = set()
        self.saved_via_stdin = 0

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        exe, *args = argv
        output = ""
        status = 0
        if exe == install.SECURITY:
            if args == ["-i"]:
                fields = shlex.split(kwargs["input"])
                assert fields[0] == "add-generic-password" and "-U" not in fields
                service, username, token = [fields[fields.index(flag) + 1] for flag in ("-s", "-a", "-w")]
                self.keychain[service] = (username, token)
                self.saved_via_stdin += 1
            else:
                service = args[args.index("-s") + 1]
                item = self.keychain.get(service)
                if item is None:
                    status = 44
                elif "-w" in args and item[0] == args[args.index("-a") + 1]:
                    output = item[1] + "\n"
        elif exe == install.LAUNCHCTL:
            operation, target, *rest = args
            if operation == "print" and target.count("/") == 2:
                plist = self.loaded.get(target)
                if plist is None:
                    status = 113
                else:
                    state = "not running" if target in self.inactive else "running"
                    output = f"\tpath = {plist}\n\tstate = {state}\n"
            elif operation == "enable":
                self.disabled.discard(target)
            elif operation == "disable":
                self.disabled.add(target)
            elif operation == "bootstrap":
                path = Path(rest[0])
                label = plistlib.loads(path.read_bytes())["Label"]
                service = f"{target}/{label}"
                assert service not in self.loaded and service not in self.disabled
                self.loaded[service] = path
            elif operation == "kickstart":
                assert not rest and target in self.loaded and target not in self.disabled
                self.inactive.remove(target)
            elif operation == "bootout":
                del self.loaded[target]
                self.inactive.discard(target)
        return subprocess.CompletedProcess(argv, status, stdout=output, stderr="")


class FakeTelegram:
    def __init__(self):
        self.calls = []
        self.backlog = []
        self.reply = [challenge()]
        self.webhook = ""
        self.bot_id_override = None

    def __call__(self, token, method, **parameters):
        agent = next(agent for agent, known in TOKENS.items() if token == known)
        self.calls.append((agent, method, parameters))
        if method == "getMe":
            return {"id": self.bot_id_override or int(token.split(":", 1)[0]), "is_bot": True,
                    "username": f"Example{agent.title()}Bot"}
        if method == "getWebhookInfo":
            return {"url": self.webhook, "pending_update_count": 0}
        if "offset" in parameters:
            return []
        if parameters.get("timeout") == 0:
            return self.backlog
        return self.reply


class InstallerTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory(prefix="bridges with spaces "))
        self.home = Path(temp) / "Local User"
        self.home.mkdir()
        self.root = Path(temp) / "Local Checkout"
        self.root.mkdir()
        (self.root / "telegram_files.py").write_bytes(b"# Shared transfer fixture\n")
        for agent, filenames in install.SOURCES.items():
            (self.root / agent).mkdir()
            for filename in filenames:
                source = (b'OWNER_ID = 0\nBOT_USERNAME = ""\n' if filename == "telegram_transport.py"
                          else b"# Test fixture\n")
                (self.root / agent / filename).write_bytes(source)
        self.installer = install.Installer(self.home, self.root)
        self.commands = FakeCommands()
        self.telegram = FakeTelegram()
        self.stdout = io.StringIO()
        self.enterContext(contextlib.redirect_stdout(self.stdout))
        self.enterContext(mock.patch.object(install, "command", self.commands))
        self.enterContext(mock.patch.object(install, "telegram", self.telegram))
        self.enterContext(mock.patch.object(install, "ask_token", TOKENS.__getitem__))
        self.enterContext(mock.patch.object(install.secrets, "token_urlsafe", return_value=NONCE))
        self.enterContext(mock.patch.dict(install.os.environ, {"CCASK_CONFIG": ""}))

    def mutate(self, action, agents):
        with self.installer.lock():
            self.installer.load_records()
            getattr(self.installer, action)(agents)

    def test_check_before_pair_has_no_credentials_or_writes(self):
        self.installer.load_records()
        self.installer.check(install.AGENTS)
        self.assertEqual(list(self.home.iterdir()), [])
        self.assertFalse(self.telegram.calls)
        self.assertFalse(any(call[0] == install.SECURITY for call in self.commands.calls))
        self.assertTrue(any(call[-1] == "--check" and call[0] == install.sys.executable
                            for call in self.commands.calls))

    def test_pair_and_install_repeat_then_stop_all(self):
        anti_config = self.installer.anti_config
        anti_config.parent.mkdir(parents=True)
        anti_config.write_text(json.dumps({"other": {"value": 42}, "sidecars": {"other": {"enabled": True}}}))
        self.mutate("pair", install.AGENTS)
        paired_calls = list(self.telegram.calls)
        self.mutate("pair", install.AGENTS)
        self.assertEqual(self.telegram.calls, paired_calls)
        self.assertEqual(len([call for call in paired_calls if call[2].get("offset") == 124]), 3)
        for _, method, parameters in paired_calls:
            if method == "getUpdates":
                self.assertEqual(set(json.loads(parameters["allowed_updates"])), {"message", "callback_query"})
        self.assertEqual(self.commands.saved_via_stdin, 2)
        self.assertEqual(self.installer.identity_file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.installer.claude_config.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(self.installer.claude_config.read_text()),
                         {"bot_token": TOKENS["claude"], "chat_id": OWNER, "wait_timeout_sec": 7200,
                          "auto_away_idle_min": 5})
        self.mutate("install", install.AGENTS)
        self.mutate("install", install.AGENTS)
        bootstraps = [call for call in self.commands.calls if call[1] == "bootstrap"]
        self.assertEqual(len(bootstraps), 3)
        for agent in ("codex", "antigravity"):
            original = self.root / agent / "telegram_transport.py"
            installed = self.installer.runtime(agent) / original.name
            transfer = self.installer.runtime(agent) / "telegram_files.py"
            self.assertEqual(transfer.read_bytes(), (self.root / transfer.name).read_bytes())
            self.assertIn("OWNER_ID = 0\n", original.read_text())
            self.assertIn(f"OWNER_ID = {OWNER}\n", installed.read_text())
            self.assertIn(f'BOT_USERNAME = "Example{agent.title()}Bot"\n', installed.read_text())
        for target, path in self.commands.loaded.items():
            job = plistlib.loads(path.read_bytes())
            self.assertTrue(Path(job["ProgramArguments"][2]).is_relative_to(self.home))
            self.assertNotIn("StartInterval", job)
            if target.endswith("com.codex.telegram-alerts"):
                self.assertIs(job["KeepAlive"], True)
        self.assertTrue(self.installer.sidecar.is_file())
        self.assertEqual(self.installer.sidecar.read_text().count(str(self.home)), 1)
        self.assertEqual(json.loads(anti_config.read_text()),
                         {"other": {"value": 42}, "sidecars": {"other": {"enabled": True},
                                                            "telegram-bridge": {"enabled": True}}})
        self.commands.calls.clear()
        self.installer.status(install.AGENTS)
        self.assertFalse(any(call[0] == install.SECURITY for call in self.commands.calls))
        self.assertIn("com.codex.telegram-alerts: running", self.stdout.getvalue())
        antigravity_settings = json.loads(anti_config.read_text())
        antigravity_settings["sidecars"]["telegram-bridge"]["other_option"] = True
        anti_config.write_text(json.dumps(antigravity_settings))
        targets = set(self.commands.loaded)
        self.mutate("stop", install.AGENTS)
        self.assertFalse(self.commands.loaded)
        self.assertEqual(self.commands.disabled, targets)
        self.assertEqual(json.loads(anti_config.read_text())["sidecars"],
                         {"other": {"enabled": True},
                          "telegram-bridge": {"enabled": False, "other_option": True}})
        self.mutate("install", install.AGENTS)
        self.assertEqual(set(self.commands.loaded), targets)
        self.assertFalse(self.commands.disabled)
        for token in TOKENS.values():
            self.assertNotIn(token, str(self.commands.calls))
            self.assertNotIn(token, self.stdout.getvalue())
            self.assertNotIn(token, self.installer.identity_file.read_text())

    def test_install_starts_only_inactive_loaded_service(self):
        self.mutate("pair", ["codex"])
        self.mutate("install", ["codex"])
        inactive = f"{self.installer.domain}/com.codex.telegram-bridge"
        self.commands.inactive.add(inactive)
        self.commands.calls.clear()

        self.mutate("install", ["codex"])
        self.mutate("install", ["codex"])

        lifecycle_calls = [call for call in self.commands.calls if call[0] == install.LAUNCHCTL
                           and call[1] in ("bootstrap", "bootout", "kickstart")]
        self.assertEqual(lifecycle_calls, [[install.LAUNCHCTL, "kickstart", inactive]])
        self.assertFalse(self.commands.inactive)

    def test_install_leaves_running_service_with_changed_launch_settings(self):
        self.mutate("pair", ["claude"])
        self.mutate("install", ["claude"])
        plist = self.installer.plist("com.ccask.telegram-daemon")
        job = plistlib.loads(plist.read_bytes())
        job["ThrottleInterval"] = 45
        plist.write_bytes(plistlib.dumps(job))
        self.commands.calls.clear()

        self.mutate("install", ["claude"])

        self.assertEqual(plistlib.loads(plist.read_bytes())["ThrottleInterval"], 45)
        self.assertFalse(any(call[1] in ("bootstrap", "bootout", "kickstart")
                             for call in self.commands.calls))
        self.assertIn("Use stop then install for claude to apply launch settings", self.stdout.getvalue())

    def test_wrong_owner_is_never_acknowledged(self):
        self.mutate("pair", ["claude"])
        self.telegram.calls.clear()
        self.telegram.reply = [challenge(sender=OWNER + 10)]
        with self.assertRaisesRegex(install.SetupError, "same Telegram account"):
            self.mutate("pair", ["codex"])
        self.assertFalse(self.commands.keychain)
        self.assertFalse(any("offset" in params for _, _, params in self.telegram.calls))
        self.assertEqual(set(json.loads(self.installer.identity_file.read_text())), {"claude"})

    def test_unrelated_or_indirect_updates_are_never_acknowledged(self):
        cases = (
            [challenge(text="/start")], [challenge(chat_type="group")],
            [challenge(via_bot={"id": 81})], [challenge(forward_origin={"type": "user"})],
            [challenge(), challenge(text="hello")],
        )
        for updates in cases:
            with self.subTest(updates=updates):
                self.telegram.calls.clear()
                self.telegram.reply = updates
                with self.assertRaisesRegex(install.SetupError, "No updates were acknowledged"):
                    self.mutate("pair", ["codex"])
                self.assertFalse(any("offset" in params for _, _, params in self.telegram.calls))
                self.assertFalse(self.installer.identity_file.exists())

    def test_webhook_backlog_and_duplicate_bots_are_rejected(self):
        self.telegram.webhook = "https://example.invalid/webhook"
        with self.assertRaisesRegex(install.SetupError, "webhook"):
            self.mutate("pair", ["claude"])
        self.telegram.webhook = ""
        self.telegram.backlog = [challenge()]
        with self.assertRaisesRegex(install.SetupError, "pending updates"):
            self.mutate("pair", ["claude"])
        self.telegram.backlog = []
        self.mutate("pair", ["claude"])
        with mock.patch.object(install, "ask_token", return_value=TOKENS["claude"]):
            with self.assertRaisesRegex(install.SetupError, "already paired"):
                self.mutate("pair", ["codex"])
        self.assertFalse(self.commands.keychain)

    def test_protects_unmanaged_files_and_loaded_labels(self):
        state = self.home / ".local/state/codex-telegram-native"
        state.mkdir(parents=True)
        (state / "queue.sqlite3").write_text("existing queue")
        with self.assertRaisesRegex(install.SetupError, "Existing codex.*state"):
            self.mutate("pair", ["codex"])
        hooks = self.home / ".claude/hooks"
        hooks.mkdir(parents=True)
        (hooks / "ccask_listen.py").write_text("existing hook")
        with self.assertRaisesRegex(install.SetupError, "Existing ccask hooks"):
            self.mutate("pair", ["claude"])
        external = f"{self.installer.domain}/com.codex.telegram-bridge"
        self.commands.loaded[external] = self.home / "Another Launcher.plist"
        self.mutate("stop", install.AGENTS)
        self.assertIn(external, self.commands.loaded)
        self.assertEqual((state / "queue.sqlite3").read_text(), "existing queue")
        self.assertEqual((hooks / "ccask_listen.py").read_text(), "existing hook")
        self.assertFalse(self.telegram.calls)

    def test_rejects_conflicting_claude_config_override(self):
        with mock.patch.dict(install.os.environ, {"CCASK_CONFIG": str(self.home / "another.json")}):
            with self.assertRaisesRegex(install.SetupError, "Unset CCASK_CONFIG"):
                self.mutate("pair", ["claude"])
        self.assertFalse(self.telegram.calls)

    def test_rejects_unmanaged_claude_transfer_module_before_pairing(self):
        hooks = self.installer.runtime("claude")
        hooks.mkdir(parents=True)
        module = hooks / "telegram_files.py"
        module.write_bytes(b"# Existing independent hooks module\n")
        with self.assertRaisesRegex(install.SetupError, "Existing ccask hooks"):
            self.mutate("pair", ["claude"])
        self.assertEqual(module.read_bytes(), b"# Existing independent hooks module\n")
        self.assertFalse(self.telegram.calls)

    def test_rejects_preexisting_keychain_service_without_reading_password(self):
        self.commands.keychain[install.KEYCHAIN_SERVICES["codex"]] = ("ExistingBot", "test-secret")
        with self.assertRaisesRegex(install.SetupError, "Existing entries are protected"):
            self.mutate("pair", ["codex"])
        self.assertFalse(self.telegram.calls)
        self.assertFalse(any(call[0] == install.SECURITY and "-w" in call for call in self.commands.calls))

    def test_recovers_pairing_if_credential_saved_before_final_record(self):
        save = self.installer.save_records

        def fail_final_write():
            if self.installer.records["codex"]["stage"] == "paired":
                raise OSError("simulated")
            save()

        with mock.patch.object(self.installer, "save_records", side_effect=fail_final_write):
            with self.assertRaises(OSError):
                self.mutate("pair", ["codex"])
        self.assertEqual(json.loads(self.installer.identity_file.read_text())["codex"]["stage"], "verified")
        with mock.patch.object(install, "ask_token", side_effect=AssertionError("unexpected prompt")):
            self.mutate("pair", ["codex"])
        self.assertEqual(json.loads(self.installer.identity_file.read_text())["codex"]["stage"], "paired")


class CredentialHandlingTests(unittest.TestCase):
    def test_no_prompt_without_tty(self):
        with mock.patch.object(install.sys.stdin, "isatty", return_value=False), \
                mock.patch.object(install.getpass, "getpass") as prompt:
            with self.assertRaisesRegex(install.SetupError, "local Terminal"):
                install.ask_token("codex")
        prompt.assert_not_called()

    def test_transport_exception_cannot_expose_url_or_token(self):
        token = TOKENS["codex"]
        with mock.patch.object(install.http.client, "HTTPSConnection") as new_connection:
            new_connection.return_value.request.side_effect = OSError(f"failed for /bot{token}/getMe")
            with self.assertRaisesRegex(install.SetupError, "Telegram getMe failed") as failure:
                install.telegram(token, "getMe")
        self.assertNotIn(token, str(failure.exception))


if __name__ == "__main__":
    unittest.main()
