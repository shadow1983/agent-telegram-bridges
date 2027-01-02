#!/usr/bin/env python3
"""Install the Claude hooks and local ccask plugin in the current user's home."""

import argparse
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
import uuid


SOURCE = Path(__file__).resolve().parent
WINDOWS = os.name == "nt"
if WINDOWS:
    sys.path.append(str(SOURCE.parent))
    try:
        import winbridge as fcntl
    except ImportError:
        fcntl = None  # Report missing Windows prerequisites in preflight.
else:
    import fcntl

SHARED_MODULE = "telegram_files.py"
SCRIPTS = (
    SHARED_MODULE,
    "ccask.py", "ccask_away.py", "ccask_common.py", "ccask_listen.py", "ccask_send.py",
    "telegram_content.py",
)
if WINDOWS:
    SCRIPTS += ("ccask_files.py", "winbridge.py")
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
        content = existing_bytes(path)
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
    if WINDOWS:
        args = hook.get("args")
        executable = Path(command)
        return (isinstance(args, list) and len(args) == 4 and args[:3] == ["-X", "utf8", "-B"]
                and isinstance(args[-1], str) and Path(args[-1]) == hook_path
                and executable.is_absolute() and executable.suffix.lower() == ".exe")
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
    if WINDOWS:
        command = {"command": str(python), "args": ["-X", "utf8", "-B", str(hook_path)]}
    else:
        command = {"command": shlex.join([str(python), "-B", str(hook_path)])}
    for event, timeout in EVENTS.items():
        groups = []
        for group in hooks.get(event, []):
            original = group.get("hooks", [])
            remaining = [hook for hook in original if not managed_hook(hook, hook_path)]
            if remaining == original:
                groups.append(group)
            elif remaining:
                groups.append(dict(group, hooks=remaining))
        wanted = {"hooks": [{"type": "command", **command, "timeout": timeout}]}
        if event == "PreToolUse":
            wanted["matcher"] = "AskUserQuestion"
        hooks[event] = groups + [wanted]


def check_path(path, directory=False):
    if WINDOWS:
        fcntl.verify_path(path)
    if path.is_symlink() or (path.exists() and not (path.is_dir() if directory else path.is_file())):
        raise SetupError(f"Unexpected file type at {path}. Move it aside before installing ccask.")


def find_windows_claude(home):
    # Windows executable lookup can implicitly search the working directory.
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        directory = Path(entry.strip('"'))
        if directory.is_absolute():
            executable = directory / "claude.exe"
            if executable.is_file():
                return str(executable)
    local = home / ".local/bin/claude.exe"
    return str(local) if local.is_file() else None


def preflight(home, claude_dir, hooks_dir, market, settings_path, python):
    if WINDOWS and (sys.version_info < (3, 12) or fcntl is None):
        raise SetupError("Windows ccask requires Python 3.12 or newer with pywin32 installed.")
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    if override and Path(override).expanduser().resolve() != claude_dir.resolve():
        raise SetupError("ccask requires Claude's default configuration directory (~/.claude).")
    override = os.environ.get("CCASK_CONFIG")
    if override and Path(override).expanduser().absolute() != home / ".config/ccask/config.json":
        raise SetupError("Unset CCASK_CONFIG before setting up the portable Claude bridge.")
    if not python.is_file() or not os.access(python, os.X_OK) or (WINDOWS and python.suffix.lower() != ".exe"):
        raise SetupError("The current Python executable must be available to Claude subprocesses.")
    if WINDOWS:
        claude = find_windows_claude(home)
        if not claude:
            raise SetupError("Install native Claude Code and make claude.exe available on PATH.")
    else:
        claude = shutil.which("claude") or shutil.which(str(home / ".local/bin/claude"))
        if not claude:
            raise SetupError("Install Claude Code and make the claude executable available on PATH.")
    for name in (*SCRIPTS, *MARKET_FILES):
        if not source_path(name).is_file():
            raise SetupError(f"Missing ccask source file: {name}")

    for path in (claude_dir, hooks_dir, market, *(market / name.parent for name in MARKET_FILES),
                 market / MOD, market / "mods"):
        check_path(path, directory=True)
        if WINDOWS and path.exists():
            fcntl.verify_owned(path, private=path != claude_dir, directory=True)
    for path in (settings_path, *(hooks_dir / name for name in SCRIPTS),
                 *(market / name for name in MARKET_FILES)):
        check_path(path)
    existing_shared_module(hooks_dir / SHARED_MODULE)
    read_settings(settings_path)
    return str(Path(claude).absolute())


def source_path(name):
    return (SOURCE.parent if name in (SHARED_MODULE, "winbridge.py") else SOURCE) / name


def existing_bytes(path):
    try:
        if WINDOWS:
            return fcntl.read_file(path, private=False)
        return path.read_bytes()
    except FileNotFoundError:
        return None


def existing_shared_module(path):
    check_path(path)
    content = existing_bytes(path)
    if content is not None and content.partition(b"\n")[0].rstrip(b"\r") != b"# Managed by agent-telegram-bridges.":
        raise SetupError("An unmanaged telegram_files.py already exists in the Claude hooks directory.")
    return content


def atomic_write(path, content, *, previous=UNCONDITIONAL):
    existing = existing_bytes(path)
    if previous is not UNCONDITIONAL and (path.is_symlink() or existing != previous):
        raise SetupError("Claude settings changed during setup. Retry to preserve the latest settings.")
    if WINDOWS:
        if existing == content:
            try:
                fcntl.verify_private(path)
                return
            except OSError:
                pass  # Replace an owned file with a private copy.
        fcntl.write_file(path, content, previous=existing, private_parent=False)
        return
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


def make_dir(path):
    if WINDOWS:
        fcntl.private_dir(path)
    else:
        path.mkdir(mode=0o700, exist_ok=True)


def copy_market(hooks_dir, market, python, home):
    common = bind_literal((SOURCE / "ccask_common.py").read_bytes(), b"INSTALL_HOME = None",
                          f"INSTALL_HOME = {str(home)!r}")
    module = bind_literal((SOURCE / MODULE).read_bytes(), b"const PYTHON = 'python3'",
                          f"const PYTHON = {json.dumps(str(python))}")
    module = bind_literal(module, b"const INSTALL_HOME: string | undefined = undefined",
                          f"const INSTALL_HOME: string | undefined = {json.dumps(str(home))}")
    for name in SCRIPTS:
        target = hooks_dir / name
        previous = existing_shared_module(target) if name == SHARED_MODULE else UNCONDITIONAL
        atomic_write(target, common if name == "ccask_common.py" else source_path(name).read_bytes(), previous=previous)
    make_dir(market)
    make_dir(market / "mods")
    make_dir(market / MOD)
    for name in MARKET_FILES:
        target = market / name
        make_dir(target.parent)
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
            if WINDOWS:
                backup = claude_dir / f"settings.json.bak-ccask-{uuid.uuid4().hex}"
                fcntl.write_file(backup, before, private_parent=False)
            else:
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
        if not WINDOWS or not claude_dir.exists():
            make_dir(claude_dir)
        make_dir(hooks_dir)
        lock = hooks_dir / ".ccask-setup.lock"
        fd = fcntl.open_lock(lock) if WINDOWS else os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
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
