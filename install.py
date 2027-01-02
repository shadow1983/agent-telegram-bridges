#!/usr/bin/env python3
"""Pair and install the three Telegram bridges for the current macOS or Windows user."""

import argparse
from contextlib import contextmanager
import getpass
import http.client
import json
import os
from pathlib import Path
import plistlib
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlencode
import warnings
from xml.parsers.expat import ExpatError


WINDOWS = sys.platform == "win32"
if WINDOWS:
    try:
        import winbridge
        import win_jobs
    except ImportError:
        winbridge = None
else:
    import fcntl

ROOT = Path(__file__).resolve().parent
AGENTS = ("codex", "claude", "antigravity")
SOURCES = {
    "codex": (
        "native_alerts.py", "native_bridge.py", "native_content.py", "native_dispatch.py",
        "native_events.py", "native_queue.py", "native_send.py", "telegram_transport.py", "bootstrap.py",
    ),
    "antigravity": (
        "antigravity_client.py", "bridge.py", "store.py", "telegram_content.py", "telegram_transport.py",
    ),
}
KEYCHAIN_SERVICES = {
    "codex": "codex-telegram-bridge.bot-token",
    "antigravity": "antigravity-telegram-bridge.bot-token",
}
JOBS = {
    "codex": (("com.codex.telegram-bridge", "native_bridge.py"),
              ("com.codex.telegram-alerts", "native_events.py")),
    "claude": (("com.ccask.telegram-daemon", "ccask_listen.py", "--daemon"),),
    "antigravity": (),
}
SECURITY = "/usr/bin/security"
LAUNCHCTL = "/bin/launchctl"
SYSTEM_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
BOT_USERNAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{4,31}", re.ASCII)
BOT_TOKEN = re.compile(r"[0-9]+:[A-Za-z0-9_-]+", re.ASCII)
PAIRING_UPDATES = '["message","callback_query"]'


class SetupError(Exception):
    """A setup failure with a user-facing message that contains no credentials."""


def positive_id(value):
    return type(value) is int and value > 0


def telegram(token, method, **parameters):
    # A fixed HTTPS origin without redirect handling keeps bot tokens on Telegram.
    connection = http.client.HTTPSConnection("api.telegram.org", timeout=22)
    try:
        connection.request("POST", f"/bot{token}/{method}", urlencode(parameters),
                           {"Content-Type": "application/x-www-form-urlencoded"})
        response = connection.getresponse()
        if response.status == 409:
            raise SetupError("Telegram reports another poller or webhook. Use a fresh, dedicated bot.")
        if response.status != 200:
            raise SetupError(f"Telegram rejected {method} (HTTP {response.status}).")
        data = json.loads(response.read(1_048_576))
        if isinstance(data, dict) and data.get("ok") is True and "result" in data:
            return data["result"]
    except (OSError, http.client.HTTPException, ValueError):
        pass
    finally:
        connection.close()
    raise SetupError(f"Telegram {method} failed. Check your connection and bot token.")


def ask_token(agent):
    if (os.environ.get("SSH_TTY") or os.environ.get("SSH_CONNECTION") or
            not (sys.stdin.isatty() and sys.stdout.isatty() and sys.stderr.isatty())):
        raise SetupError("Run pair in your local Terminal to enter the bot token privately.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            token = getpass.getpass(f"Paste the new {agent} bot token (hidden): ").strip()
    except (OSError, EOFError, getpass.GetPassWarning):
        raise SetupError("A local terminal with hidden input is required for pair.") from None
    if not BOT_TOKEN.fullmatch(token):
        raise SetupError("The bot token has an invalid format.")
    return token


def bot_identity(token, records):
    bot = telegram(token, "getMe")
    if (not isinstance(bot, dict) or bot.get("is_bot") is not True or
            not positive_id(bot.get("id")) or not isinstance(bot.get("username"), str) or
            not BOT_USERNAME.fullmatch(bot["username"]) or str(bot["id"]) != token.split(":", 1)[0]):
        raise SetupError("Telegram did not return a valid bot identity.")
    if any(bot["id"] == record["bot_id"] or
           bot["username"].casefold() == record["username"].casefold() for record in records.values()):
        raise SetupError("This bot is already paired. Use a different dedicated bot for each bridge.")
    webhook = telegram(token, "getWebhookInfo")
    if not isinstance(webhook, dict) or webhook.get("url") != "":
        raise SetupError("This bot has a webhook. Use a fresh, dedicated bot.")
    if (webhook.get("pending_update_count") != 0 or
            telegram(token, "getUpdates", timeout=0, allowed_updates=PAIRING_UPDATES) != []):
        raise SetupError("This bot has pending updates. Use a fresh, dedicated bot.")
    return {"bot_id": bot["id"], "username": bot["username"]}


def prove_owner(token, username, expected_owner):
    nonce = secrets.token_urlsafe(24)
    print(f"Open https://t.me/{username}?start={nonce} in Telegram and press Start.", flush=True)
    print(f"You can also send /start {nonce} in the private chat with the bot.", flush=True)
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        updates = telegram(token, "getUpdates", timeout=12, allowed_updates=PAIRING_UPDATES)
        if updates == []:
            continue
        if not isinstance(updates, list) or len(updates) != 1 or not isinstance(updates[0], dict):
            raise SetupError("Pairing received unexpected updates. No updates were acknowledged.")
        update = updates[0]
        message = update.get("message")
        indirect = ("via_bot", "forward_origin", "forward_date", "forward_from",
                    "forward_from_chat", "is_automatic_forward", "sender_chat")
        if (isinstance(message, dict) and message.get("text") == f"/start {nonce}" and
                not any(field in message for field in indirect)):
            sender, chat = message.get("from"), message.get("chat")
            if (isinstance(sender, dict) and sender.get("is_bot") is False and positive_id(sender.get("id"))
                    and isinstance(chat, dict) and chat.get("type") == "private"
                    and type(chat.get("id")) is int and chat["id"] == sender["id"]
                    and type(update.get("update_id")) is int and update["update_id"] >= 0):
                if expected_owner is not None and sender["id"] != expected_owner:
                    raise SetupError("Use the same Telegram account that owns your other paired bridge bots.")
                # Telegram acknowledges only updates strictly below the requested offset.
                remaining = telegram(token, "getUpdates", timeout=0, offset=update["update_id"] + 1,
                                     allowed_updates=PAIRING_UPDATES)
                if remaining != []:
                    raise SetupError("New updates arrived during pairing. Use a fresh, dedicated bot.")
                return sender["id"]
        raise SetupError("Pairing requires the exact challenge from a human private chat. No updates were acknowledged.")
    raise SetupError("Pairing timed out. Run pair again with a fresh bot.")


def command(argv, *, timeout=25, **kwargs):
    try:
        if WINDOWS:
            kwargs.update(encoding="utf-8", errors="replace")
        return subprocess.run(argv, text=True, capture_output=True, check=False, timeout=timeout, **kwargs)
    except (OSError, subprocess.SubprocessError):
        platform = "Windows" if WINDOWS else "macOS"
        raise SetupError(f"A required {platform} command did not complete.") from None


def path_exists(path):
    return path.exists() or path.is_symlink()


def read_file(path, private=False):
    if WINDOWS:
        return winbridge.read_file(path, private=private)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or
                (private and stat.S_IMODE(info.st_mode) != 0o600)):
            raise SetupError("An existing configuration file has unsafe ownership or permissions.")
        return stream.read()


def parse_object(raw):
    obj = json.loads(raw)
    if not isinstance(obj, dict):
        raise SetupError("An existing configuration file must contain a JSON object.")
    return obj


def json_bytes(obj):
    return (json.dumps(obj, indent=2, ensure_ascii=False) + "\n").encode()


def write_file(path, data, *, mode=0o600, previous=None, private_parent=True):
    if WINDOWS:
        winbridge.write_file(path, data, previous=previous, private_parent=private_parent)
        return
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if (read_file(path) if path_exists(path) else None) != previous:
            raise SetupError("A setup file changed during the operation. Close the owning app and retry.")
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


class Installer:
    def __init__(self, home, root=ROOT):
        self.home = home
        self.root = root
        self.config = home / ".config/agent-telegram-bridges"
        self.identity_file = self.config / "identities.json"
        self.claude_config = home / ".config/ccask/config.json"
        self.anti_config = home / ".gemini/config/config.json"
        self.sidecar = home / ".gemini/config/sidecars/telegram-bridge/sidecar.json"
        self.launch_dir = home / "Library/LaunchAgents"
        if WINDOWS:
            self.scheduler = None
        else:
            self.domain = f"gui/{os.getuid()}"
        self.records = {}
        self.record_bytes = None

    def safe_path(self, path):
        if WINDOWS:
            winbridge.verify_path(path)
            for parent in reversed(path.relative_to(self.home).parents):
                candidate = self.home / parent
                if parent != Path(".") and candidate.exists():
                    winbridge.verify_owned(candidate, directory=True)
            return
        for parent in reversed(path.relative_to(self.home).parents):
            if parent == Path("."):
                continue
            candidate = self.home / parent
            if path_exists(candidate):
                info = candidate.lstat()
                if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
                    raise SetupError("An existing setup directory has unsafe ownership or is a symbolic link.")
        if path.is_symlink():
            raise SetupError("An existing setup path is a symbolic link.")

    @contextmanager
    def lock(self):
        self.safe_path(self.config / ".lock")
        if WINDOWS:
            fd = winbridge.open_lock(self.config / ".lock")
            try:
                try:
                    winbridge.flock(fd, winbridge.LOCK_EX | winbridge.LOCK_NB)
                except BlockingIOError:
                    raise SetupError("Another bridge setup operation is already in progress.") from None
                yield
            finally:
                os.close(fd)
            return
        self.config.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(self.config / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise SetupError("The setup lock has unsafe ownership or permissions.")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise SetupError("Another bridge setup operation is already in progress.") from None
            yield
        finally:
            os.close(fd)

    def load_records(self):
        self.safe_path(self.identity_file)
        if path_exists(self.identity_file):
            if WINDOWS:
                winbridge.verify_private(self.config)
            self.record_bytes = read_file(self.identity_file, private=True)
            self.records = parse_object(self.record_bytes)
        bot_ids, usernames, owners = set(), set(), set()
        for agent, record in self.records.items():
            if (agent not in AGENTS or not isinstance(record, dict) or
                    set(record) != {"bot_id", "username", "owner_id", "stage"} or
                    not positive_id(record["bot_id"]) or not positive_id(record["owner_id"]) or
                    not isinstance(record["username"], str) or not BOT_USERNAME.fullmatch(record["username"]) or
                    record["stage"] not in ("verified", "paired", "managed")):
                raise SetupError("The local bridge identity file is invalid.")
            bot_ids.add(record["bot_id"])
            usernames.add(record["username"].casefold())
            owners.add(record["owner_id"])
        if len(owners) > 1 or len(bot_ids) != len(self.records) or len(usernames) != len(self.records):
            raise SetupError("The local bridge identities disagree about the owner or bot assignment.")

    def save_records(self):
        data = json_bytes(self.records)
        write_file(self.identity_file, data, previous=self.record_bytes)
        self.record_bytes = data

    def runtime(self, agent):
        if agent == "claude":
            return self.home / ".claude/hooks"
        return self.home / ".local/share" / f"{agent}-telegram-bridge"

    def source_names(self, agent):
        names = ("telegram_files.py", *SOURCES[agent])
        return (*names, "winbridge.py") if WINDOWS else names

    def source_path(self, agent, filename):
        base = self.root if filename in ("telegram_files.py", "winbridge.py") else self.root / agent
        return base / filename

    def plist(self, label):
        return self.launch_dir / f"{label}.plist"

    def sidecar_settings(self):
        self.safe_path(self.anti_config)
        previous = read_file(self.anti_config) if path_exists(self.anti_config) else None
        config = parse_object(previous) if previous is not None else {}
        sidecars = config.get("sidecars", {})
        if not isinstance(sidecars, dict) or not isinstance(sidecars.get("telegram-bridge", {}), dict):
            raise SetupError("Antigravity's sidecar settings have an unsupported format.")
        return previous, config, sidecars

    def job_state(self, label, *, managed):
        if WINDOWS:
            for agent, jobs in JOBS.items():
                for name, script, *args in jobs:
                    if name == label:
                        return self.scheduler.state(label, self.runtime(agent), script, args, managed=managed)
            raise SetupError("Unknown Windows bridge task.")
        target = f"{self.domain}/{label}"
        result = command([LAUNCHCTL, "print", target])
        if result.returncode:
            return None
        fields = [line.strip() for line in result.stdout.splitlines()]
        path_field = f"path = {self.plist(label)}"
        quoted_field = f'path = "{self.plist(label)}"'
        if not managed or (path_field not in fields and quoted_field not in fields):
            raise SetupError(f"{label} is already loaded from an unmanaged installation.")
        return "running" if "state = running" in fields else "loaded"

    def guard(self, agent):
        record = self.records.get(agent)
        managed = record is not None and record["stage"] == "managed"
        if WINDOWS:
            token = winbridge.token_path(agent, self.home)
            self.safe_path(token)
            if record is None and path_exists(token):
                raise SetupError(f"An unmanaged {agent} bot token already exists.")
        if agent == "claude":
            self.safe_path(self.claude_config)
            override = os.environ.get("CCASK_CONFIG")
            if override and Path(override).expanduser().absolute() != self.claude_config:
                raise SetupError("Unset CCASK_CONFIG before setting up the portable Claude bridge.")
            if record is None and path_exists(self.claude_config.parent):
                raise SetupError("Existing ccask configuration or state needs to be managed separately.")
            hooks = self.runtime(agent)
            self.safe_path(hooks / ".probe")
            if not managed and (any(hooks.glob("ccask*.py")) or
                                path_exists(hooks / "telegram_content.py") or
                                path_exists(hooks / "telegram_files.py") or
                                path_exists(hooks / "ccask-marketplace") or
                                (WINDOWS and path_exists(hooks / "winbridge.py"))):
                raise SetupError("Existing ccask hooks or plugin files need to be managed separately.")
        else:
            state = self.home / ".local/state"
            destinations = [self.runtime(agent), state / f"{agent}-telegram-bridge"]
            if agent == "codex":
                destinations.append(state / "codex-telegram-native")
            for path in destinations:
                self.safe_path(path / ".probe")
                if not managed and path_exists(path):
                    raise SetupError(f"Existing {agent} bridge files or state need to be managed separately.")
        if agent == "antigravity":
            self.safe_path(self.sidecar)
            _, _, sidecars = self.sidecar_settings()
            if (path_exists(self.sidecar.parent) or "telegram-bridge" in sidecars) and not managed:
                raise SetupError("An unmanaged Antigravity Telegram sidecar already exists.")
            if path_exists(self.sidecar):
                self.verify_sidecar()
        for label, script, *args in JOBS[agent]:
            if WINDOWS:
                self.scheduler.get(label, self.runtime(agent), script, args, managed=managed)
                continue
            plist = self.plist(label)
            self.safe_path(plist)
            if path_exists(plist):
                if not managed:
                    raise SetupError(f"{label} already has an unmanaged launch agent.")
                self.verify_job(agent, label, script, args)
            if self.job_state(label, managed=managed) and not path_exists(plist):
                raise SetupError(f"{label} is loaded but its managed property list is missing.")

    def verify_job(self, agent, label, script, args):
        job = plistlib.loads(read_file(self.plist(label)))
        expected = ["-B", str(self.runtime(agent) / script), *args]
        if (not isinstance(job, dict) or job.get("Label") != label or
                not isinstance(job.get("ProgramArguments"), list) or job["ProgramArguments"][1:] != expected or
                "Program" in job or job.get("WorkingDirectory") != str(self.runtime(agent))):
            raise SetupError(f"{label} no longer points to the managed bridge.")

    def verify_sidecar(self):
        sidecar = parse_object(read_file(self.sidecar))
        script = self.runtime("antigravity") / "bridge.py"
        args = [*win_jobs.python_flags(), str(script)] if WINDOWS else [str(script)]
        if (sidecar.get("args") != args or
                (WINDOWS and sidecar.get("command") != sys.executable)):
            raise SetupError("Antigravity's sidecar no longer points to the managed bridge.")

    def gui_check(self, agents):
        if WINDOWS:
            if self.scheduler is None and any(JOBS[agent] for agent in agents):
                self.scheduler = win_jobs.Scheduler()
            return
        if any(JOBS[agent] for agent in agents) and command([LAUNCHCTL, "print", self.domain]).returncode:
            raise SetupError("Open a Terminal in your signed-in macOS desktop session and retry.")

    def helper(self, path, args, description):
        flags = win_jobs.python_flags() if WINDOWS else ["-B"]
        result = command([sys.executable, *flags, str(path), *args], timeout=600)
        if result.returncode:
            lines = result.stderr.strip().splitlines()
            # These project helpers emit one deliberately sanitized diagnostic line.
            if (len(lines) == 1 and len(lines[0]) <= 500 and lines[0].isprintable() and
                    lines[0].startswith(("ccask setup: ", "codex setup: "))):
                detail = re.sub(r"[0-9]+:[A-Za-z0-9_-]+", "[redacted]", lines[0])
                detail = detail.partition(": ")[2].replace(str(self.home), "~")
                raise SetupError(f"{description} failed. {detail}")
            raise SetupError(f"{description} failed. Check that the agent CLI and its local configuration are ready.")

    def check_sources(self, agent):
        if agent == "claude":
            self.helper(self.root / "ccask/setup_claude.py", ["--check"], "Claude setup check")
            return
        for filename in self.source_names(agent):
            if not self.source_path(agent, filename).is_file():
                raise SetupError(f"Required source file is missing: {agent}/{filename}.")
        self.transport_source(agent, 1, "ExampleSetupBot")
        if agent == "codex":
            self.helper(self.root / "codex/bootstrap.py", ["--check"], "Codex bootstrap check")
        elif not WINDOWS and not any((parent / name).is_dir()
                     for parent in (Path("/Applications"), self.home / "Applications")
                     for name in ("Antigravity.app", "Antigravity Desktop.app")):
            print("antigravity: desktop app not found in Applications. Install or locate it before starting the sidecar.")

    def check(self, agents):
        self.gui_check(agents)
        for agent in agents:
            self.guard(agent)
            self.check_sources(agent)
            record = self.records.get(agent)
            paired = record is not None and record["stage"] != "verified"
            print(f"{agent}: check passed; {'paired' if paired else 'pairing required'}.")

    def require_empty_keychain(self, agent):
        found = command([SECURITY, "find-generic-password", "-s", KEYCHAIN_SERVICES[agent]])
        if found.returncode != 44:  # errSecItemNotFound (-25300) as an exit status
            raise SetupError(f"Cannot verify an unused {agent} Keychain service. Existing entries are protected.")

    def pair(self, agents):
        self.gui_check(agents)
        for agent in agents:
            self.guard(agent)
            if not WINDOWS and agent not in self.records and agent in KEYCHAIN_SERVICES:
                self.require_empty_keychain(agent)
        for agent in agents:
            identity = self.records.get(agent)
            if identity is not None and identity["stage"] != "verified":
                print(f"{agent}: already paired.")
                continue
            if WINDOWS and identity is not None:
                if path_exists(winbridge.token_path(agent, self.home)):
                    self.verify_token(agent, winbridge.read_token(agent, self.home))
                    if agent == "claude":
                        self.windows_claude_config(identity)
                    self.check_pairing(agent)
                    identity["stage"] = "paired"
                    self.save_records()
                    print(f"{agent}: paired.")
                    continue
            elif identity is not None:
                if ((agent == "claude" and path_exists(self.claude_config)) or
                        (agent in KEYCHAIN_SERVICES and self.keychain_token(agent, identity))):
                    self.check_pairing(agent)
                    identity["stage"] = "paired"
                    self.save_records()
                    print(f"{agent}: paired.")
                    continue
                if agent in KEYCHAIN_SERVICES:
                    self.require_empty_keychain(agent)
            token = ask_token(agent)
            bot = bot_identity(token, {name: record for name, record in self.records.items() if name != agent})
            if identity is None:
                owner = next((record["owner_id"] for record in self.records.values()), None)
                identity = {**bot, "owner_id": prove_owner(token, bot["username"], owner), "stage": "verified"}
                self.records[agent] = identity
                self.save_records()
            elif any(identity[key] != value for key, value in bot.items()):
                raise SetupError("An interrupted pairing can only resume with the same bot.")
            if WINDOWS:
                winbridge.save_token(agent, token, self.home)
                if agent == "claude":
                    self.windows_claude_config(identity)
                self.check_pairing(agent)
            elif agent == "claude":
                config = {"bot_token": token, "chat_id": identity["owner_id"],
                          "wait_timeout_sec": 7200, "auto_away_idle_min": 5}
                write_file(self.claude_config, json_bytes(config))
            else:
                service, username = KEYCHAIN_SERVICES[agent], identity["username"]
                # Both interpolated fields passed their restricted ASCII grammars above.
                completed = command([SECURITY, "-i"], input=(
                    f'add-generic-password -s "{service}" -a "{username}" -T /usr/bin/security -w "{token}"\n'))
                if completed.returncode or self.keychain_token(agent, identity) != token:
                    raise SetupError(f"Could not save the {agent} bot token in Keychain.")
            identity["stage"] = "paired"
            self.save_records()
            print(f"{agent}: paired.")

    def keychain_token(self, agent, record):
        result = command([SECURITY, "find-generic-password", "-s", KEYCHAIN_SERVICES[agent],
                          "-a", record["username"], "-w"])
        return result.stdout.strip() if result.returncode == 0 else ""

    def check_pairing(self, agent):
        record = self.records[agent]
        if agent == "claude":
            config = parse_object(read_file(self.claude_config, private=True))
            if type(config.get("chat_id")) is not int or config["chat_id"] != record["owner_id"]:
                raise SetupError("The ccask configuration belongs to a different Telegram owner.")
            if WINDOWS and "bot_token" in config:
                raise SetupError("Windows uses DPAPI for the Claude token. The existing ccask configuration contains a bot token.")
        if WINDOWS:
            token = winbridge.read_token(agent, self.home)
        elif agent == "claude":
            token = config.get("bot_token")
        else:
            token = self.keychain_token(agent, record)
        self.verify_token(agent, token)

    def verify_token(self, agent, token):
        record = self.records[agent]
        if (not isinstance(token, str) or not BOT_TOKEN.fullmatch(token) or
                token.split(":", 1)[0] != str(record["bot_id"])):
            raise SetupError(f"The configured {agent} token does not match its paired bot.")

    def windows_claude_config(self, identity):
        if path_exists(self.claude_config):
            return  # check_pairing validates an existing file without changing its settings.
        config = {"chat_id": identity["owner_id"], "wait_timeout_sec": 7200, "auto_away_idle_min": 5}
        write_file(self.claude_config, json_bytes(config))

    def transport_source(self, agent, owner_id, username):
        source = (self.root / agent / "telegram_transport.py").read_text(encoding="utf-8")
        for pattern, value in ((r"^OWNER_ID = 0$", f"OWNER_ID = {owner_id}"),
                               (r'^BOT_USERNAME = ""$', f'BOT_USERNAME = "{username}"')):
            source, count = re.subn(pattern, value, source, flags=re.MULTILINE)
            if count != 1:
                raise SetupError(f"The {agent} transport source has invalid configuration placeholders.")
        return source.encode()

    def install_sources(self, agent, record):
        changed = False
        for filename in self.source_names(agent):
            destination = self.runtime(agent) / filename
            self.safe_path(destination)
            if filename == "telegram_transport.py":
                data = self.transport_source(agent, record["owner_id"], record["username"])
            else:
                data = self.source_path(agent, filename).read_bytes()
            previous = read_file(destination) if path_exists(destination) else None
            if previous != data:
                write_file(destination, data, previous=previous)
                changed = True
        return changed

    def install_job(self, agent, label, script, args):
        if WINDOWS:
            self.scheduler.install(label, self.runtime(agent), script, args)
            return
        path = self.plist(label)
        runtime = self.runtime(agent)
        job = {
            "Label": label,
            "ProgramArguments": [sys.executable, "-B", str(runtime / script), *args],
            "WorkingDirectory": str(runtime),
            "EnvironmentVariables": {"PATH": SYSTEM_PATH},
            "RunAtLoad": True,
            "KeepAlive": {"SuccessfulExit": False},
            "ThrottleInterval": 30,
        }
        if label == "com.codex.telegram-alerts":
            job["KeepAlive"] = True
        if agent == "claude":
            log = self.home / "Library/Logs/ccask-daemon.log"
            self.safe_path(log)
            log.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            job["StandardErrorPath"] = str(log)
            job["EnvironmentVariables"]["CCASK_CONFIG"] = str(self.claude_config)
        data = plistlib.dumps(job)
        previous = read_file(path) if path_exists(path) else None
        state = self.job_state(label, managed=True)
        target = f"{self.domain}/{label}"
        if data != previous:
            if state is None:
                write_file(path, data, previous=previous)
            else:
                print(f"Use stop then install for {agent} to apply launch settings for {label}.")
        if command([LAUNCHCTL, "enable", target]).returncode:
            raise SetupError(f"Could not enable managed service {label}. Run install again to retry.")
        if state == "loaded":
            started = command([LAUNCHCTL, "kickstart", target])
        elif state is None:
            started = command([LAUNCHCTL, "bootstrap", self.domain, str(path)])
        else:
            return
        if started.returncode:
            raise SetupError(f"Could not start managed service {label}. Run install again to retry.")

    def configure_sidecar(self, enabled):
        previous, config, sidecars = self.sidecar_settings()
        entry = sidecars.get("telegram-bridge")
        if not enabled and entry is None:
            return
        if entry is not None and entry.get("enabled") is enabled:
            return
        config.setdefault("sidecars", {}).setdefault("telegram-bridge", {})["enabled"] = enabled
        mode = stat.S_IMODE(self.anti_config.stat().st_mode) if previous is not None else 0o600
        write_file(self.anti_config, json_bytes(config), mode=mode, previous=previous, private_parent=False)

    def install(self, agents):
        self.gui_check(agents)
        for agent in agents:
            self.guard(agent)
            if agent not in self.records or self.records[agent]["stage"] == "verified":
                raise SetupError(f"Run pair for {agent} in your local Terminal before installing.")
            self.check_pairing(agent)
            self.check_sources(agent)
        for agent in agents:
            record = self.records[agent]
            running = any(self.job_state(label, managed=True) == "running" for label, *_ in JOBS[agent])
            # Reserve these destinations before creating them so an interrupted install can resume.
            if record["stage"] != "managed":
                record["stage"] = "managed"
                self.save_records()
            if agent == "claude":
                self.helper(self.root / "ccask/setup_claude.py", [], "Claude hook and plugin setup")
                changed = True
            else:
                changed = self.install_sources(agent, record)
            if agent == "codex":
                self.helper(self.runtime(agent) / "bootstrap.py", [], "Codex queue initialization")
            if agent == "antigravity":
                script = str(self.runtime(agent) / "bridge.py")
                args = [*win_jobs.python_flags(), script] if WINDOWS else [script]
                sidecar = json_bytes({
                    "display_name": "Telegram Bridge", "description": "Private Telegram bridge for Antigravity.",
                    "command": sys.executable, "args": args,
                    "restart_policy": "always",
                })
                previous = read_file(self.sidecar) if path_exists(self.sidecar) else None
                if sidecar != previous:
                    write_file(self.sidecar, sidecar, previous=previous)
                self.configure_sidecar(True)
                print("antigravity: installed. Open or restart Antigravity Desktop to start the sidecar.")
            else:
                for label, script, *args in JOBS[agent]:
                    self.install_job(agent, label, script, args)
                print(f"{agent}: installed.")
                if running and changed:
                    print(f"Use stop then install for {agent} to load updated code in running services.")

    def status(self, agents):
        registered = [agent for agent in agents if self.records.get(agent, {}).get("stage") == "managed"]
        self.gui_check(registered)
        for agent in agents:
            if agent not in registered:
                stages = {"verified": "pairing incomplete", "paired": "paired; not installed"}
                print(f"{agent}: {stages.get(self.records.get(agent, {}).get('stage'), 'not installed by this setup')}.")
                continue
            self.guard(agent)
            if agent == "antigravity":
                _, _, sidecars = self.sidecar_settings()
                enabled = sidecars.get("telegram-bridge", {}).get("enabled") is True
                status = "configured and enabled" if self.sidecar.is_file() and enabled else "disabled or incomplete"
                print(f"antigravity: {status}. Antigravity Desktop manages the running process.")
            for label, *_ in JOBS[agent]:
                status = self.job_state(label, managed=True) or "stopped"
                print(f"{label}: {status}.")

    def stop(self, agents):
        registered = [agent for agent in agents if self.records.get(agent, {}).get("stage") == "managed"]
        self.gui_check(registered)
        for agent in registered:
            self.guard(agent)
        for agent in agents:
            if agent not in registered:
                print(f"{agent}: no managed service installed.")
                continue
            if agent == "antigravity":
                self.configure_sidecar(False)
                print("antigravity: disabled. Restart Antigravity Desktop to stop the sidecar.")
                continue
            for label, script, *args in reversed(JOBS[agent]):
                if WINDOWS:
                    self.scheduler.stop(label, self.runtime(agent), script, args)
                    continue
                if not path_exists(self.plist(label)):
                    continue
                target = f"{self.domain}/{label}"
                if command([LAUNCHCTL, "disable", target]).returncode:
                    raise SetupError(f"Could not disable managed service {label}.")
                if self.job_state(label, managed=True) and command([LAUNCHCTL, "bootout", target]).returncode:
                    raise SetupError(f"Could not stop managed service {label}.")
            platform_jobs = "Windows tasks" if WINDOWS else "launch agents"
            print(f"{agent}: managed {platform_jobs} stopped.")
            if agent == "claude":
                print("Claude Code hooks are still installed and can use the bot when invoked.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "pair", "install", "status", "stop"))
    parser.add_argument("agents", nargs="*", metavar="agent", help="codex, claude, antigravity (default: all)")
    args = parser.parse_args(argv)
    if any(agent not in AGENTS for agent in args.agents):
        parser.error("each agent must be codex, claude or antigravity")
    agents = tuple(dict.fromkeys(args.agents)) if args.agents else AGENTS
    try:
        if sys.platform not in ("darwin", "win32") or sys.version_info < (3, 12) or (
                not WINDOWS and os.geteuid() == 0):
            raise SetupError("Run this setup on macOS or Windows with Python 3.12 or later as your own user.")
        if WINDOWS and winbridge is None:
            raise SetupError("Install the Windows dependencies with python -m pip install -r requirements-windows.txt.")
        installer = Installer(Path.home())
        if args.action in ("pair", "install", "stop"):
            with installer.lock():
                installer.load_records()
                getattr(installer, args.action)(agents)
        else:
            installer.load_records()
            getattr(installer, args.action)(agents)
        return 0
    except SetupError as error:
        print(error, file=sys.stderr)
    except (OSError, ValueError, EOFError, plistlib.InvalidFileException, ExpatError) as error:
        if WINDOWS and winbridge is not None and isinstance(error, win_jobs.JobError):
            print(error, file=sys.stderr)
        else:
            print("Setup could not read or write a local file. Check its format, ownership and permissions.", file=sys.stderr)
    except KeyboardInterrupt:
        print("Setup cancelled.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
