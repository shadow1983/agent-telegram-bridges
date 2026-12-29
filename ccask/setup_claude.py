#!/usr/bin/env python3
"""Install the Claude hooks and local ccask plugin in the current user's home."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile


SOURCE = Path(__file__).resolve().parent
SCRIPTS = (
    "ccask.py", "ccask_away.py", "ccask_common.py", "ccask_listen.py", "ccask_send.py",
    "telegram_content.py",
)
MARKET_NAME = "ccask"
MOD = Path("mods/ccask-bridge")
PLUGIN_ID = "ccask-bridge@ccask"
MANIFEST = MOD / ".claude-plugin/plugin.json"
MODULE = MOD / "hooks/register.ts"
MARKET_FILES = (
    Path(".claude-plugin/marketplace.json"), MODULE, MOD / "hooks/hooks.json",
    MOD / "types/index.d.ts", MANIFEST,
)
EVENTS = {"PreToolUse": 7300, "Stop": 30, "Notification": 30}
UNCONDITIONAL = object()


class SetupError(Exception):
    pass


def read_settings(path):
    try:
        content = path.read_bytes() if path.exists() else None
        settings = json.loads(content) if content and content.strip() else {}
    except ValueError:
        raise SetupError(f"Cannot parse {path}. Repair its JSON and retry.") from None
    if not isinstance(settings, dict) or not isinstance(settings.get("hooks", {}), dict):
        raise SetupError(f"Expected a settings object and a hooks object in {path}.")
    if settings.get("disableAllHooks") is True or settings.get("allowManagedHooksOnly") is True:
        raise SetupError(f"Claude user hooks are disabled in {path}.")
    for event in EVENTS:
        groups = settings.get("hooks", {}).get(event, [])
        if not isinstance(groups, list) or any(
            not isinstance(group, dict) or not isinstance(group.get("hooks", []), list)
            or any(not isinstance(hook, dict) for hook in group.get("hooks", []))
            for group in groups
        ):
            raise SetupError(f"Expected a list of hook groups for {event} in {path}.")
    return content, settings


def managed_hook(hook, hook_path):
    command = hook.get("command")
    if not isinstance(command, str) or hook.get("type") != "command":
        return False
    try:
        args = shlex.split(command)
    except ValueError:
        return False
    if len(args) not in (2, 3) or args[-1] != str(hook_path):
        return False
    if len(args) == 3:
        return args[1] == "-B" and Path(args[0]).is_absolute()
    return re.fullmatch(r"python(?:3(?:\.\d+)?)?", Path(args[0]).name) is not None


def merge_hooks(settings, python, hook_path):
    hooks = settings.setdefault("hooks", {})
    command = shlex.join([str(python), "-B", str(hook_path)])
    for event, timeout in EVENTS.items():
        groups = []
        for group in hooks.get(event, []):
            original = group.get("hooks", [])
            remaining = [hook for hook in original if not managed_hook(hook, hook_path)]
            if remaining == original:
                groups.append(group)
            elif remaining:
                groups.append(dict(group, hooks=remaining))
        wanted = {"hooks": [{"type": "command", "command": command, "timeout": timeout}]}
        if event == "PreToolUse":
            wanted["matcher"] = "AskUserQuestion"
        hooks[event] = groups + [wanted]


def check_path(path, directory=False):
    if path.is_symlink() or (path.exists() and not (path.is_dir() if directory else path.is_file())):
        raise SetupError(f"Unexpected file type at {path}. Move it aside before installing ccask.")


def preflight(home, claude_dir, hooks_dir, market, settings_path, python):
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    if override and Path(override).expanduser().resolve() != claude_dir.resolve():
        raise SetupError("ccask requires Claude's default configuration directory (~/.claude).")
    override = os.environ.get("CCASK_CONFIG")
    if override and Path(override).expanduser().absolute() != home / ".config/ccask/config.json":
        raise SetupError("Unset CCASK_CONFIG before setting up the portable Claude bridge.")
    if not python.is_file() or not os.access(python, os.X_OK):
        raise SetupError("The current Python executable must be available to Claude subprocesses.")
    claude = shutil.which("claude") or shutil.which(str(home / ".local/bin/claude"))
    if not claude:
        raise SetupError("Install Claude Code and make the claude executable available on PATH.")
    for name in (*SCRIPTS, *MARKET_FILES):
        if not (SOURCE / name).is_file():
            raise SetupError(f"Missing ccask source file: {name}")

    for path in (claude_dir, hooks_dir, market, *(market / name.parent for name in MARKET_FILES),
                 market / MOD, market / "mods"):
        check_path(path, directory=True)
    for path in (settings_path, *(hooks_dir / name for name in SCRIPTS),
                 *(market / name for name in MARKET_FILES)):
        check_path(path)
    read_settings(settings_path)
    return str(Path(claude).absolute())


def atomic_write(path, content, *, previous=UNCONDITIONAL):
    existing = path.read_bytes() if path.exists() else None
    if previous is not UNCONDITIONAL and (path.is_symlink() or existing != previous):
        raise SetupError("Claude settings changed during setup. Retry to preserve the latest settings.")
    if existing == content and stat.S_IMODE(path.stat().st_mode) == 0o600:
        return
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
        if previous is not UNCONDITIONAL:
            latest = path.read_bytes() if path.exists() else None
            if path.is_symlink() or latest != previous:
                raise SetupError("Claude settings changed during setup. Retry to preserve the latest settings.")
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def bind_literal(source, marker, replacement):
    if source.count(marker) != 1:
        raise SetupError("The ccask source is missing an installation path marker.")
    return source.replace(marker, replacement.encode())


def copy_market(hooks_dir, market, python, home):
    common = bind_literal((SOURCE / "ccask_common.py").read_bytes(), b"INSTALL_HOME = None",
                          f"INSTALL_HOME = {str(home)!r}")
    module = bind_literal((SOURCE / MODULE).read_bytes(), b"const PYTHON = 'python3'",
                          f"const PYTHON = {json.dumps(str(python))}")
    module = bind_literal(module, b"const INSTALL_HOME: string | undefined = undefined",
                          f"const INSTALL_HOME: string | undefined = {json.dumps(str(home))}")
    for name in SCRIPTS:
        atomic_write(hooks_dir / name, common if name == "ccask_common.py" else (SOURCE / name).read_bytes())
    market.mkdir(mode=0o700, exist_ok=True)
    (market / "mods").mkdir(mode=0o700, exist_ok=True)
    (market / MOD).mkdir(mode=0o700, exist_ok=True)
    for name in MARKET_FILES:
        target = market / name
        target.parent.mkdir(mode=0o700, exist_ok=True)
        atomic_write(target, module if name == MODULE else (SOURCE / name).read_bytes())


def run_claude(executable, home, *args, listing=False):
    command = (executable, "plugin", *args)
    try:
        result = subprocess.run(command, cwd=home, stdin=subprocess.DEVNULL, capture_output=True,
                                timeout=90, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise SetupError(f"Could not run {shlex.join(command)}.") from None
    if result.returncode:
        raise SetupError(f"{shlex.join(command)} failed with exit code {result.returncode}. "
                         "Your Claude Code installation must support user-scoped plugins.")
    if listing:
        try:
            rows = json.loads(result.stdout)
        except ValueError:
            rows = None
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise SetupError(f"Cannot read the JSON listing from {shlex.join(command)}.")
        return rows
    return None


def marketplace_registration(claude, home, directory):
    rows = run_claude(claude, home, "marketplace", "list", "--json", listing=True)
    match = next((row for row in rows if row.get("name") == MARKET_NAME), None)
    if match is not None:
        source = match.get("path") or match.get("installLocation")
        if (match.get("source", "directory") != "directory" or not isinstance(source, str)
                or not Path(source).is_absolute() or Path(source).resolve() != directory.resolve()):
            raise SetupError(f"The ccask marketplace already points somewhere other than {directory}.")
    return match


def installed_plugin(claude, home):
    rows = run_claude(claude, home, "list", "--json", listing=True)
    return next((row for row in rows if row.get("id") == PLUGIN_ID and row.get("scope") == "user"), None)


def install(home, claude, claude_dir, hooks_dir, market, settings_path, python):
    before, _ = read_settings(settings_path)
    registration = marketplace_registration(claude, home, market)
    plugin = installed_plugin(claude, home)
    version = json.loads((SOURCE / MANIFEST).read_bytes())["version"]
    backed_up = False

    def backup_settings():
        nonlocal backed_up
        if before is not None and not backed_up:
            with tempfile.NamedTemporaryFile(prefix="settings.json.bak-ccask-", dir=claude_dir,
                                             delete=False) as backup:
                backup.write(before)
            backed_up = True

    def change(*args):
        backup_settings()
        run_claude(claude, home, *args, "--scope", "user")

    copy_market(hooks_dir, market, python, home)
    if registration is None:
        change("marketplace", "add", str(market))
        if marketplace_registration(claude, home, market) is None:
            raise SetupError("Claude did not register the local ccask marketplace.")
    if plugin is None:
        change("install", PLUGIN_ID)
        plugin = installed_plugin(claude, home)
    elif plugin.get("version") not in (None, version):
        change("update", PLUGIN_ID)
        plugin = installed_plugin(claude, home)
    if plugin is not None and plugin.get("enabled") is False:
        change("enable", PLUGIN_ID)
        plugin = installed_plugin(claude, home)
    if (plugin is None or plugin.get("enabled") is not True or plugin.get("errors")
            or plugin.get("version") not in (None, version)):
        raise SetupError("Claude did not report the expected ccask-bridge version as enabled in user scope.")

    content, settings = read_settings(settings_path)
    old_settings = json.dumps(settings, ensure_ascii=False)
    merge_hooks(settings, python, hooks_dir / "ccask.py")
    if json.dumps(settings, ensure_ascii=False) != old_settings:
        backup_settings()
        updated = (json.dumps(settings, indent=2, ensure_ascii=False) + "\n").encode()
        atomic_write(settings_path, updated, previous=content)
    elif content is not None:
        atomic_write(settings_path, content, previous=content)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Check prerequisites without changes")
    args = parser.parse_args(argv)
    home = Path.home().absolute()
    claude_dir = home / ".claude"
    hooks_dir = claude_dir / "hooks"
    settings_path = claude_dir / "settings.json"
    market = hooks_dir / "ccask-marketplace"
    python = Path(sys.executable).absolute()
    try:
        claude = preflight(home, claude_dir, hooks_dir, market, settings_path, python)
        if args.check:
            print("Claude bridge prerequisites found.")
            return 0
        claude_dir.mkdir(mode=0o700, exist_ok=True)
        hooks_dir.mkdir(mode=0o700, exist_ok=True)
        fd = os.open(hooks_dir / ".ccask-setup.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            install(home, claude, claude_dir, hooks_dir, market, settings_path, python)
        finally:
            os.close(fd)
    except (OSError, SetupError) as error:
        print(f"ccask setup: {error}", file=sys.stderr)
        return 1
    print("Claude hooks installed and ccask-bridge enabled. Restart open Claude sessions to load them.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
