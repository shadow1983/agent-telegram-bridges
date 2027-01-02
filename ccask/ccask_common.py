"""Shared configuration, state paths and permissions, locks, listener
registrations, Telegram API calls, and text splitting.

The hook and daemon share their configuration, state directories, and
~/.claude/hooks/.ccask.lock. Installation binds the scripts to a home directory.

The ccask-bridge module in each Claude session records its status in sessions/,
writes replies to outbox/, and takes incoming messages from inbox/<key>/.

The token is held in memory and stays out of output, logs, and arguments. New
directories use mode 0700 and new files use 0600. The state directory retains
its existing permissions.
"""

import contextlib
import json
import os
import pathlib
import re
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request

from telegram_content import DEFAULT_TITLE, safe_title

INSTALL_HOME = None  # Bound by setup_claude.py in its installed copy.
WINDOWS = os.name == "nt"
source = pathlib.Path(__file__).resolve().parent
if INSTALL_HOME is None and source.name == "ccask" and (source.parent / "install.py").is_file():
    sys.path.append(str(source.parent))

if WINDOWS:
    import winbridge as fcntl
else:
    import fcntl

VERSION = "ccask 3.1 (2026-12-26)"
API = "https://api.telegram.org/bot{token}/{method}"
TG_LIMIT = 4096          # Telegram message limit in UTF-16 code units.
SENT_TTL = 3 * 24 * 3600 # Retention for the mapping from messages to their senders.
KNOWN_TTL = 15 * 60      # Keep a project known for this long after its listener exits.
MAX_AGE = 15 * 60        # Maximum delivery age for a Telegram message.
NAME_BAD = re.compile(r"[^\w.-]")
SESSION_LIVE = 60        # Maximum heartbeat age for a live session.
SESSION_TTL = 24 * 3600  # Retention for stale session registrations.
SESSION_KEY = re.compile(r"s-[0-9a-fA-F]{8}")
TITLE_LIMIT = 80         # Session title limit in bot messages.
FORWARD_KEYS = ("forward_origin", "forward_from", "forward_from_chat", "forward_sender_name",
                "forward_date", "is_automatic_forward", "via_bot")


class ConfigError(Exception):
    """Missing or incomplete configuration. The message omits its contents."""


# ---------- paths and permissions ----------

def bridge_home():
    return pathlib.Path(INSTALL_HOME) if INSTALL_HOME is not None else pathlib.Path.home()


def config_path():
    default = bridge_home() / ".config" / "ccask" / "config.json"
    return default if INSTALL_HOME is not None else pathlib.Path(os.environ.get("CCASK_CONFIG", default))


def state_dir():
    return config_path().parent


def shared_lock_path():
    """Share the ccask.py lock so one process can call getUpdates at a time."""
    return bridge_home() / ".claude" / "hooks" / ".ccask.lock"


def listeners_dir():
    return state_dir() / "listeners"     # Matches LISTENERS in ccask.py.


def spool_dir():
    return state_dir() / "spool"         # Matches SPOOL in ccask.py.


def seen_path():
    return state_dir() / "seen.json"     # Matches SEEN in ccask.py.


def sessions_dir():
    return state_dir() / "sessions"      # Matches SESSIONS in ccask.py.


def notify_path():
    return state_dir() / "notify.json"   # Matches NOTIFY in ccask.py.


def outbox_dir():
    return state_dir() / "outbox"


def downloads_dir():
    return state_dir() / "downloads"


def reserved_windows_name(name):
    if hasattr(os.path, "isreserved"):
        return os.path.isreserved(name)
    return pathlib.PureWindowsPath(name).is_reserved()


def safe_project(name):
    """Return a safe, nonempty directory name using letters, digits, '-', '_', and '.'."""
    name = NAME_BAD.sub("_", (name or "").strip())
    if WINDOWS:
        name = name.rstrip(".")
        if reserved_windows_name(name):
            name = "_" + name
    if not name.strip("."):
        name = "_" * max(1, len(name))
    if name.startswith("."):
        name = "_" + name[1:]
    return name


def project_name(value):
    """Use the supplied project name or default to the current directory name."""
    return safe_project((value or "").strip() or pathlib.Path.cwd().name)


def inbox_dir(project):
    return state_dir() / "inbox" / safe_project(project)


def ensure_dir(path):
    """Create missing directories under state_dir with mode 0700.

    Existing directories, including state_dir, retain their permissions.
    """
    path = pathlib.Path(path)
    base = state_dir()
    if WINDOWS:
        fcntl.private_dir(path)
        return
    try:
        rel = path.relative_to(base)
    except ValueError:
        path.mkdir(parents=True, exist_ok=True)
        return
    if not base.exists():
        base.mkdir(parents=True, mode=0o700)
    cur = base
    for part in rel.parts:
        cur = cur / part
        try:
            cur.mkdir(mode=0o700)
            os.chmod(cur, 0o700)         # Set the mode explicitly because mkdir honors umask.
        except FileExistsError:
            pass


# ---------- configuration and API ----------

def read_private_json(path):
    if WINDOWS:
        return json.loads(fcntl.read_file(path))
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise ConfigError("Unsafe permissions or ownership on the ccask configuration.")
        return json.load(stream)


def read_config():
    """Load the configuration, verifying the pinned installation's paired bot and owner."""
    path = config_path()
    try:
        cfg = (read_private_json(path) if WINDOWS or INSTALL_HOME is not None
               else json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        raise ConfigError(f"Cannot read configuration at {path}") from None
    if not isinstance(cfg, dict):
        raise ConfigError(f"Unexpected configuration format at {path}")
    if WINDOWS:
        if "bot_token" in cfg:
            raise ConfigError("The Windows ccask configuration must use the paired credential store.")
        try:
            cfg["bot_token"] = fcntl.read_token("claude", home=bridge_home())
        except (OSError, ValueError):
            raise ConfigError("Cannot read the paired Claude credential.") from None
    token, owner = cfg.get("bot_token"), cfg.get("chat_id")
    if not isinstance(token, str) or ":" not in token or owner is None or not str(owner).strip():
        raise ConfigError(f"Missing bot_token or chat_id in {path}")
    if WINDOWS or INSTALL_HOME is not None:
        pairing = bridge_home() / ".config" / "agent-telegram-bridges" / "identities.json"
        try:
            records = read_private_json(pairing)
        except (OSError, ValueError):
            raise ConfigError("Cannot read the local Telegram bridge identities.") from None
        identity = records.get("claude") if isinstance(records, dict) else None
        if (not isinstance(identity, dict) or identity.get("stage") not in ("paired", "managed")
                or type(identity.get("bot_id")) is not int or identity["bot_id"] <= 0
                or type(owner) is not int or owner <= 0 or type(identity.get("owner_id")) is not int
                or owner != identity["owner_id"]
                or not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token)
                or token.partition(":")[0] != str(identity["bot_id"])):
            raise ConfigError("The configured Telegram bot or owner differs from the paired Claude identity.")
    return cfg


def load_config():
    """Return (token, chat_id) from the configuration or raise ConfigError."""
    cfg = read_config()
    return cfg["bot_token"].strip(), str(cfg["chat_id"]).strip()


def call(token, method, payload, timeout):
    req = urllib.request.Request(
        API.format(token=token, method=method),
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def http_code(exc):
    return exc.code if isinstance(exc, urllib.error.HTTPError) else None


def is_permanent(exc):
    """Treat 4xx errors as permanent except 429, which can be retried after a delay."""
    code = http_code(exc)
    return code is not None and 400 <= code < 500 and code != 429


def describe_error(exc):
    """Describe a network error without exposing the token in the URL."""
    code = http_code(exc)
    return f"HTTP {code}" if code is not None else type(exc).__name__


# ---------- files ----------

def try_lock(fd):
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def unlock(fd):
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


def open_lock(path):
    if WINDOWS:
        return fcntl.open_lock(path)
    ensure_dir(path.parent)
    return os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)


def open_windows_private(path, flags):
    fcntl.verify_path(path)
    fd = os.open(path, flags | os.O_BINARY, 0o600)
    try:
        fcntl.verify_private(fd)
    except OSError:
        os.close(fd)
        raise
    return fd


@contextlib.contextmanager
def file_lock(path):
    """Hold a short blocking lock while updating a small file."""
    fd = open_lock(path)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def write_json(path, obj):
    """Write a mode 0600 file atomically so readers see a complete version."""
    ensure_dir(path.parent)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{os.urandom(3).hex()}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = open_windows_private(tmp, flags) if WINDOWS else os.open(tmp, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
        replace_file(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def replace_file(source, target):
    if WINDOWS:
        # Python readers do not share delete access on Windows. Let them close first.
        for _ in range(10):
            try:
                os.replace(source, target)
                return
            except OSError as error:
                if getattr(error, "winerror", None) not in (32, 33):
                    raise
                time.sleep(0.02)
    os.replace(source, target)


def read_json(path, default):
    try:
        data = fcntl.read_file(path) if WINDOWS else path.read_text(encoding="utf-8")
        return json.loads(data)
    except Exception:
        return default


def notify_on():
    """Match ccask.py and default to enabled if the setting cannot be read."""
    try:
        return json.loads(notify_path().read_text(encoding="utf-8"))["on"] is not False
    except Exception:
        return True


# ---------- listener registrations ----------

def proc_start(pid):
    """Return the process start time to detect PID reuse, or None if unknown."""
    if WINDOWS:
        return fcntl.process_start(pid)
    try:
        with open(f"/proc/{int(pid)}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[19]
    except Exception:
        pass
    try:
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(int(pid))],
                             capture_output=True, text=True, timeout=3).stdout.strip()
        return out or None
    except Exception:
        return None


def registration_live(info):
    """A registration is live when its PID and process start time still match.

    Trust the PID when the start time is unavailable.
    """
    if not isinstance(info, dict) or "start" not in info:
        return False
    try:
        pid = int(info["pid"])
        if WINDOWS:
            if not fcntl.process_alive(pid):
                return False
        else:
            os.kill(pid, 0)
    except PermissionError:
        pass
    except Exception:
        return False
    if info["start"] is None:
        return True
    now = proc_start(pid)
    return now is None or now == info["start"]


def idle_seconds(ioreg):
    """Return local keyboard and mouse inactivity, or None if unavailable."""
    try:
        if WINDOWS:
            import win32api

            last = win32api.GetLastInputInfo()
            return ((win32api.GetTickCount() - last) & 0xFFFFFFFF) / 1000
        out = subprocess.run([ioreg, "-c", "IOHIDSystem"], capture_output=True,
                             text=True, timeout=3).stdout
        found = re.findall(r'"HIDIdleTime"\s*=\s*(\d+)', out)
        return min(int(ns) for ns in found) / 1e9
    except Exception:
        return None


def touch_seen(projects):
    if not projects:
        return
    now = time.time()
    with file_lock(state_dir() / "seen.lock"):
        seen = read_json(seen_path(), {})
        if not isinstance(seen, dict):
            seen = {}
        seen = {p: t for p, t in seen.items()
                if isinstance(t, (int, float)) and t > now - KNOWN_TTL}
        for p in projects:
            seen[p] = now
        write_json(seen_path(), seen)


def forget_seen(projects):
    if not projects:
        return
    with file_lock(state_dir() / "seen.lock"):
        seen = read_json(seen_path(), {})
        if isinstance(seen, dict):
            write_json(seen_path(), {p: t for p, t in seen.items() if p not in projects})


def live_projects():
    """Return projects with live listeners. Drop stale registrations and forget
    their projects immediately when a process has exited or its PID was reused."""
    live, dead = set(), set()
    folder = listeners_dir()
    if not folder.exists():
        return live
    for reg in folder.glob("*.json"):
        info = read_json(reg, None)
        if registration_live(info):
            if info.get("project"):         # The daemon has no project.
                live.add(info["project"])
            continue
        reg.unlink(missing_ok=True)
        if isinstance(info, dict) and info.get("project"):
            dead.add(info["project"])
    touch_seen(sorted(live))
    forget_seen(dead - live)
    return live


def known_projects():
    """Return sorted known projects and currently live projects.

    A project is known while it listens and for KNOWN_TTL seconds afterward.
    """
    live = live_projects()
    seen = read_json(seen_path(), {})
    now = time.time()
    known = set(live)
    if isinstance(seen, dict):
        known |= {p for p, t in seen.items()
                  if isinstance(t, (int, float)) and t > now - KNOWN_TTL}
    return sorted(known, key=str.lower), live


# ---------- ccask-bridge sessions ----------

def number(value):
    """Read a numeric field from another process, defaulting to 0 for invalid values."""
    ok = isinstance(value, (int, float)) and not isinstance(value, bool) and abs(value) < 1e12
    return value if ok else 0


def clean(text):
    """Strip unpaired surrogates left by JavaScript string slicing."""
    return text.encode("utf-8", "ignore").decode()


def one_line(value):
    return " ".join(clean(value).split()) if isinstance(value, str) else ""


def deadline_of(item):
    """Return expires if present, or 15 minutes after date."""
    if not isinstance(item, dict):
        return 0
    return number(item.get("expires")) or number(item.get("date")) + MAX_AGE


def is_session(target):
    """Check whether the recipient is a ccask-bridge session key."""
    return isinstance(target, str) and SESSION_KEY.fullmatch(target) is not None


def display_title(value, fallback):
    title = safe_title(value, max_length=len(value) if isinstance(value, str) else TITLE_LIMIT)
    if title == DEFAULT_TITLE:
        return fallback
    return title if len(title) <= TITLE_LIMIT else title[:TITLE_LIMIT - 1] + "…"


def sessions():
    """Return sessions by key, sorted by title.

    Each entry contains title, project, state, since, beat, and live. The state
    files may contain missing or incorrectly typed fields.
    """
    found = {}
    folder = sessions_dir()
    if not folder.exists():
        return found
    now = time.time()
    for f in folder.glob("*.json"):
        info = read_json(f, None)
        if not isinstance(info, dict):
            info = {}
        beat = number(info.get("heartbeat"))
        live = abs(now - beat) <= SESSION_LIVE   # Allow only the same skew into the future.
        try:
            last = beat if 0 < beat <= now + SESSION_LIVE else f.stat().st_mtime
            if last < now - SESSION_TTL:
                f.unlink()
                continue
        except FileNotFoundError:
            continue
        key = info.get("key")
        if not is_session(key):
            key = "s-" + f.stem[:8]
        if not is_session(key) or (
                key in found and (found[key]["live"], found[key]["beat"]) >= (live, beat)):
            continue
        cwd = info.get("cwd")
        project = one_line(info.get("project")) or (
            one_line(pathlib.PurePath(cwd).name) if isinstance(cwd, str) else "")
        display_project = display_title(project, "")
        title = display_title(info.get("title"), f"{display_project} · {key}" if display_project else key)
        state = info.get("state")
        found[key] = {"title": title, "project": project, "beat": beat,
                      "state": state if state in ("working", "waiting") else "idle",
                      "since": number(info.get("state_since")),
                      "live": live}
    return dict(sorted(found.items(), key=lambda kv: (kv[1]["title"].lower(), kv[0])))


# ---------- reply routing ----------

def sent_map_path():
    return state_dir() / "sent.json"


def record_sent(message_id, project, title=None):
    """Remember which project or session sent message_id so replies reach it.

    Keep the session title available after the session closes.
    """
    if not isinstance(project, str) or safe_project(project) != project:
        return                              # The file had an invalid project name.
    now = time.time()
    with file_lock(state_dir() / "sent.lock"):
        sent = read_json(sent_map_path(), {})
        if not isinstance(sent, dict):
            sent = {}
        sent = {k: v for k, v in sent.items()
                if isinstance(v, dict) and v.get("at", 0) > now - SENT_TTL}
        sent[str(message_id)] = {"project": project, "at": now}
        if title:
            sent[str(message_id)]["title"] = title
        write_json(sent_map_path(), sent)


def sent_entry(message_id):
    sent = read_json(sent_map_path(), {})
    entry = sent.get(str(message_id)) if isinstance(sent, dict) else None
    if isinstance(entry, dict) and entry.get("at", 0) > time.time() - SENT_TTL:
        return entry
    return {}


def sent_project(message_id):
    project = sent_entry(message_id).get("project")
    return project if isinstance(project, str) else None


# ---------- text ----------

def utf16_len(text):
    return len(text.encode("utf-16-le", errors="surrogatepass")) // 2


def split_text(text, limit=TG_LIMIT):
    """Split text into chunks of at most limit UTF-16 code units.

    Break at the last newline in the second half when available, or at the
    limit. The chunks preserve the original text apart from whitespace-only
    chunks, which Telegram rejects.
    """
    chunks = []
    while text:
        if utf16_len(text) <= limit:
            chunks.append(text)
            break
        units = cut = 0
        for ch in text:
            step = 2 if ord(ch) > 0xFFFF else 1
            if units + step > limit:
                break
            units += step
            cut += 1
        newline = text.rfind("\n", 0, cut)
        if newline >= cut // 2:
            cut = newline + 1
        chunks.append(text[:cut])
        text = text[cut:]
    return [c for c in chunks if c.strip()]
