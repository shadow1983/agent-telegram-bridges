#!/usr/bin/env python3
"""Wait for one message from the Telegram owner and print it for a project.

Claude can run this as a background command.

  python3 ccask_listen.py --project NAME [--timeout SECONDS]

The project defaults to the current directory name. Its name keeps letters,
digits, "-", "_", and "." and replaces other characters with "_".

A received message prints one JSON line and exits with code 0.

  {"from": "telegram", "project": "NAME", "text": "...", "message_id": N, "date": N}

A downloaded attachment sets "has_attachment", "file_path", and "caption".
Its text includes the local path and any caption. Unsupported content with a
caption can still be delivered as caption text with "has_attachment".
A forwarded message sets "forwarded" to true and adds a note so Claude
treats the content as a quotation. After a timeout (3300 seconds by default),
"text" is null and the exit code is 0. A missing configuration returns a
null text, a "config" error, and code 1. Fatal Telegram errors return null
text, an "unauthorized", "forbidden", "not_found", or "conflict" error, and code 3.

Each listener records its PID and process start time in listeners/<pid>-<id>.json
next to the configuration, then checks inbox/<project>/. One process holds
poller.lock, calls getUpdates, and routes messages to inboxes. When it exits,
another listener can take over.

The ccask-bridge module handles its own session. It records the title, state,
and heartbeat in sessions/<id>.json, reads inbox/<key>/, and writes replies to
outbox/ for ccask_send.py --outbox. A session key is "s-" followed by eight ID
characters. A session remains live for one minute after its heartbeat. A busy
session can receive its queued message when free. After six hours the message
expires. The bot reports an unavailable session at routing time. If a session
closes before taking a pending message, the daemon waits CLOSED_AFTER seconds,
then removes the message and tells the owner.

Messages are routed in this order.

  1. A reply to a project message, session reply, or mirror goes to its sender.
     A reply to an unknown message with no explicit address prompts for a recipient.
  2. "name: text" or "/name text" goes to a matching project by full name or
     unique prefix of at least three characters, or to a session by key or
     unique full project name. Matching ignores case and strips the address.
  3. If there is one recipient, it receives the message unless an unavailable
     session is currently selected.
  4. If a project or session is selected, it receives the message.
  5. The bot prompts for a recipient using buttons. The answer sets the current
     selection. After two minutes the bot reports the message as undelivered.

Replies and explicit addresses leave the selection alone. A selected project
expires after 30 minutes of message inactivity or 15 minutes without its
listener. A selected session expires when its registration disappears.

The bot consumes standalone commands and /notify with an optional argument.
Forwarded messages and captions are routed as content. /sessions (/chats, /s)
lists recipients and lets you select one. /session (/chat) shows the current
session and its state. /status lists open sessions, notification settings, and
away mode. /notify [on|off] controls mirroring from live ccask-bridge sessions.
When disabled, mirrors are sent only in away mode. /help and /start show help.
The poller registers the command menu when the list changes.

Messages and button taps require both chat.id and from.id to match the configured
chat_id. The bot reports undelivered messages when they are too old (15 minutes),
have no recipient, or contain unsupported content such as a sticker.

Telegram allows one getUpdates poller per bot. The shared
~/.claude/hooks/.ccask.lock prevents conflicts with ccask.py. The poller releases
it for YIELD_GAP seconds between short polls. ccask.py holds it while waiting
for a question reply and spools unrelated messages and routing taps for listeners.
The listener acknowledges taps for closed questions with "Expired".

LaunchAgent can run a persistent poller.

  python3 ccask_listen.py --daemon

The daemon waits for poller.lock and holds it until exit. A session listener
can retain the lock until it exits. The daemon registers the command menu,
retrying periodically on failure, routes messages, handles commands, and
retries replies that have remained in outbox/ for OUTBOX_AGE seconds.
It prints nothing to stdout and ignores --project and --timeout.
SIGTERM stops the daemon. Unauthorized, forbidden, and not_found errors exit
with 0 to prevent a restart. Conflict exits with 3 to allow a restart.
The daemon's listeners/<pid>-daemon.json registration has no project field.
ccask.py sees it as a live listener and spools updates without making the
daemon a routing destination.

The listener runs independently of away mode. The bot token stays private.
"""

import argparse
from contextlib import suppress
import json
import os
import pathlib
import re
import signal
import subprocess
import sys
import time
import traceback

import ccask_common as common
import ccask_send
import telegram_files

DEFAULT_TIMEOUT = 3300
MAX_AGE = common.MAX_AGE  # Delivery age limit, also used to expire inbox and spool entries.
SESSION_MAX_AGE = 6 * 3600   # Maximum time to wait for a busy session.
CLOSED_AFTER = 120       # Delay before removing messages for a closed session.
OUTBOX_AGE = 30          # Give the module this long to send a reply first.
SENDING_AGE = 5 * 60     # Retry *.sending files older than this.
ERROR_TRIES = 20         # Update retry limit when the error notice could not be sent.
SWEEP_LIMIT = 5          # Cap replies per pass so incoming messages can be routed promptly.
TIDY_EVERY = 3600        # Daemon cleanup interval.
TEXT_TTL = 24 * 3600     # Retention for *.failed and .tmp files in outbox/ and sessions/.
ASK_TTL = 2 * 60         # Time to choose a recipient.
MENU_TTL = 10 * 60       # Lifetime of /sessions buttons.
CURRENT_IDLE = 30 * 60   # Message inactivity before forgetting the current project.
MENU_RETRY = 300         # Minimum delay between registration attempts for the command menu.
POLL_CHUNK = 20          # Seconds per long poll while holding the shared lock.
YIELD_GAP = 3            # Release the lock longer than the two-second ccask.py retry interval.
LOCK_RETRY = 2           # Retry interval while a question holds the shared lock.
INBOX_CHECK = 0.5        # Listener inbox check interval.
ERROR_PAUSE = 3          # Initial retry delay after a transient error. It doubles on each retry.
MAX_BACKOFF = 60
STATE_TTL = 24 * 3600    # How long the saved update ID stays valid.
MARK_TTL = 3600          # Retention for delivered-message markers.
LEFTOVER_AGE = 60        # Cleanup age for orphaned .tmp and .taken files.
BUTTON_LIMIT = 40
PREVIEW = 300            # Characters of message preview in the recipient prompt.
FORWARD_NOTE = "forwarded message — not the owner's own words"
FATAL = {401: "unauthorized", 403: "forbidden", 404: "not_found", 409: "conflict"}
NOTES = {
    "old": "Message is over 15 minutes old",
    "expired": "Message expired after 6 hours in the session queue",
    "nobody": "No open sessions",
    "unsupported": "This message contains no supported text or file",
}

PREFIX_RES = (
    re.compile(r"\s*/([^\s@:/]+)(?:@\S+)?[\s:]+(.*)", re.S),   # /garden message
    re.compile(r"\s*([^\s:/]+):\s*(.*)", re.S),                # garden: message
)
COMMAND_RE = re.compile(r"\s*/(?:(sessions|session|chats|chat|status|help|start|s)(?:@\S+)?"
                        r"|(notify)(?:@\S+)?(?:\s+(.*?))?)\s*$", re.I | re.S)
MIN_PREFIX = 3

BOT_COMMANDS = [
    {"command": "sessions", "description": "Choose a Claude session"},
    {"command": "session", "description": "Show the current session and its status"},
    {"command": "status", "description": "Show open sessions and where questions go"},
    {"command": "notify", "description": "Task completion notifications"},
    {"command": "help", "description": "Help"},
]
NO_SESSIONS = ("There are no open Claude sessions. Open a session on your computer and "
               "it will appear here automatically.")
ICONS = {"working": "⏳", "waiting": "💬", "idle": "🟢"}
STATES = {"working": "working", "waiting": "waiting for your reply", "idle": "idle"}
NOTIFY_TEXTS = {
    True: "🔔 Notifications are on. Open sessions send turn completions and requests even while you are at your computer.",
    False: "🔕 Notifications are off. Turn completions and requests are sent only while you are away.",
}
NOTIFY_USAGE = "Use /notify, /notify on, or /notify off."
HELP = """Send messages to Claude Code sessions and receive their questions and replies here.

Open a session on your computer to start. A busy session receives your message when it is free.

Send files, photos, videos, audio or voice messages with an optional caption. Downloads are limited to 20 MiB. Claude can send local files up to 50 MiB when you explicitly ask it to use ccask_send.py --send-file.

Choose where a message goes.
• Use Reply on a session message to send it to that session.
• Use "project: message" or "/project message" when the project has one matching session.
• Messages without an address go to the only open session or the current session. The bot prompts for a recipient when needed.

/sessions (/chats) — Choose the current session
/session (/chat) — Show the current session and its status
/status — Show open sessions and where questions go
/notify on|off — Change task completion notifications
/help — Show this help

If Claude is waiting on a question in Telegram, commands wait until the question is closed."""

touch_seen = common.touch_seen          # Local alias used by tests.
known_projects = common.known_projects


class Fatal(Exception):
    """A fatal Telegram error."""


# ---------- state files ----------

def path(name):
    return common.state_dir() / name


def emit(out, obj):
    out.write(json.dumps(obj, ensure_ascii=False) + "\n")
    out.flush()


def sleep_until(seconds, deadline):
    time.sleep(max(0, min(seconds, deadline - time.time())))


def register(project):
    reg = common.listeners_dir() / f"{os.getpid()}-{os.urandom(4).hex()}.json"
    common.write_json(reg, {"pid": os.getpid(), "start": common.proc_start(os.getpid()),
                            "project": project, "started": time.time()})
    touch_seen([project])
    return reg


def unregister(reg, project):
    reg.unlink(missing_ok=True)
    try:
        touch_seen([project])           # Keep the project known for another 15 minutes.
    except Exception:
        pass


def uid_of(f):
    head = f.name.split(".")[0]
    return int(head) if head.isdigit() else None


def mark_path(uid):
    return path("delivered") / str(uid)


def put_inbox(project, item):
    """Queue a message. An identical update ID replaces a pending item or skips
    an item that was already delivered."""
    if mark_path(item["update_id"]).exists():
        return False
    common.write_json(common.inbox_dir(project) / f"{item['update_id']}.json",
                      dict(item, project=project))
    return True


def take_inbox(project):
    """Return the next message (or None) and the count dropped due to age."""
    folder = common.inbox_dir(project)
    dropped = 0
    if not folder.exists():
        return None, 0
    files = [f for f in folder.glob("*.json") if uid_of(f) is not None]
    for f in sorted(files, key=uid_of):
        uid = uid_of(f)
        common.ensure_dir(mark_path(uid).parent)
        os.close(os.open(str(mark_path(uid)), os.O_CREAT | os.O_WRONLY, 0o600))
        claimed = f.with_name(f"{f.name}.{os.getpid()}.{os.urandom(3).hex()}.taken")
        try:
            os.rename(f, claimed)       # Exactly one listener claims the file.
        except FileNotFoundError:
            continue
        item = common.read_json(claimed, None)
        claimed.unlink(missing_ok=True)
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            continue
        if common.number(item.get("date")) < time.time() - MAX_AGE:
            dropped += 1
            continue
        return item, dropped
    return None, dropped


def has_inbox(project):
    folder = common.inbox_dir(project)
    return folder.exists() and any(uid_of(f) is not None for f in folder.glob("*.json"))


def tidy():
    """Clean orphaned files and stale inbox, spool, and marker entries.

    Runs at startup and every TIDY_EVERY seconds in daemon mode. Returns the
    NOTES keys for dropped messages.
    """
    base = common.state_dir()
    now = time.time()
    dropped = set()
    for sub in ("inbox", "spool", "listeners", "delivered"):
        folder = base / sub
        if not folder.exists():
            continue
        for f in folder.rglob("*"):
            try:
                if not f.is_file():
                    continue
                st = f.stat()
                # Renaming to .taken preserves the claim timestamp.
                age = now - (st.st_ctime if f.suffix == ".taken" else st.st_mtime)
                if f.name.endswith((".tmp", ".taken")):
                    if age > LEFTOVER_AGE:
                        f.unlink()
                elif sub == "delivered":
                    if age > MARK_TTL:
                        f.unlink()
                elif sub == "inbox" and f.suffix == ".json":
                    item = common.read_json(f, None)
                    if common.deadline_of(item) < now:
                        f.unlink()
                        dropped.add("expired" if isinstance(item, dict) and item.get("expires")
                                    else "old")
                elif sub == "spool" and f.suffix == ".json" and age > MAX_AGE:
                    upd = common.read_json(f, {})
                    f.unlink()
                    if isinstance(upd, dict) and "message" in upd:
                        dropped.add("old")
            except FileNotFoundError:
                pass
    for f in base.glob(".*.tmp"):            # Incomplete state writes, such as routed.json.
        try:
            if now - f.stat().st_mtime > LEFTOVER_AGE:
                f.unlink()
        except FileNotFoundError:
            pass
    for sub in ("outbox", "sessions"):       # Retain reply text and titles only as needed.
        for f in (base / sub).glob("*") if (base / sub).exists() else ():
            try:
                if f.name.endswith((".failed", ".tmp")) and now - f.stat().st_mtime > TEXT_TTL:
                    f.unlink()
            except FileNotFoundError:
                pass
    common.sessions()                        # Clean stale session registrations.
    common.live_projects()                   # Clean dead listener registrations.
    return dropped


def notify(token, chat_id, reasons):
    """Send one best-effort delivery notice to the owner."""
    if not reasons:
        return
    text = "⚠️ Message undelivered. " + ". ".join(NOTES[r] for r in sorted(reasons)) + "."
    try:
        common.call(token, "sendMessage", {"chat_id": chat_id, "text": text}, 20)
    except Exception:
        pass


def by_prefix(text, projects, sessions=None):
    """Return the matched project or session key and the text without its prefix."""
    for rx in PREFIX_RES:
        m = rx.match(text)
        if not m:
            continue
        word, rest = m.group(1).lower(), m.group(2).strip()
        if not rest:
            return None, text
        exact = [p for p in projects if p.lower() == word]
        if exact:
            return exact[0], rest
        named = [k for k, s in (sessions or {}).items()
                 if word in (k.lower(), common.safe_project(s["project"]).lower())]
        named = [k for k in named if sessions[k]["live"]] or named
        if named:
            return (named[0], rest) if len(named) == 1 else (None, text)
        if len(word) >= MIN_PREFIX:
            found = [p for p in projects if p.lower().startswith(word)]
            if len(found) == 1:
                return found[0], rest
        return None, text
    return None, text


def short(text, limit):
    return text if len(text) <= limit else text[: limit - 1] + "…"


def preview(item):
    return short(item["text"] or "Telegram attachment", PREVIEW)


def label(session):
    """Show the project and session title, skipping duplicate project names."""
    project, title = common.display_title(session["project"], ""), session["title"]
    if not project or title == project or title.startswith(f"{project} · "):
        return title
    return f"{project} · {title}"


def lasted(since):
    """Format the time in the current state, or return an empty string if unknown."""
    minutes = int(max(0, time.time() - since) // 60)
    if not since:
        return ""
    if minutes < 1:
        return "under a minute"
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60} h {minutes % 60} min"


def sweep_outbox(token, chat_id):
    """Retry session replies the module could not send."""
    folder = common.outbox_dir()
    if not folder.exists():
        return
    tried = 0
    for f in sorted([*folder.glob("*.json"), *folder.glob("*.sending")]):
        try:
            limit = SENDING_AGE if f.suffix == ".sending" else OUTBOX_AGE
            if time.time() - f.stat().st_mtime < limit:
                continue
            if tried == SWEEP_LIMIT:
                return
            tried += 1
            if ccask_send.send_outbox(f, token, chat_id) == ccask_send.RETRY:
                return                           # Retry the rest on the next pass.
        except Exception as e:
            print(f"ccask_listen: outbox {f.name}: {type(e).__name__}", file=sys.stderr)


def session_queue():
    """Map each session with a nonempty inbox to its pending files."""
    folder = path("inbox")
    queue = {}
    for box in (folder.glob("s-*") if folder.exists() else ()):
        files = [f for f in box.glob("*.json") if uid_of(f) is not None]
        if files and common.is_session(box.name):
            queue[box.name] = files
    return queue


def queued_title(key, files, sessions):
    if key in sessions:
        return sessions[key]["title"]
    item = common.read_json(max(files, key=uid_of), None)
    return common.display_title(item.get("session_title"), key) if isinstance(item, dict) else key


def told(token, chat_id, text):
    """Notify the owner and return False if the failure can be retried."""
    try:
        common.call(token, "sendMessage", {"chat_id": chat_id, "text": text}, 20)
    except Exception as e:
        return common.is_permanent(e)
    return True


def drop_expired(token, chat_id):
    """Remove expired messages for busy sessions and tell the owner."""
    now = time.time()
    for key, files in session_queue().items():
        items = [(f, common.read_json(f, None)) for f in files]
        old = [f for f, item in items if isinstance(item, dict) and common.deadline_of(item) < now]
        if not old:
            continue
        title = queued_title(key, old, common.sessions())
        if not told(token, chat_id, f"⚠️ Message undelivered. Session “{title}” stayed busy "
                                    f"and the message expired."):
            return
        for f in old:
            f.unlink(missing_ok=True)


def drop_closed(token, chat_id, gone):
    """Remove undelivered messages for closed sessions and tell the owner.

    gone maps session keys to when the daemon first saw them offline. The
    macOS monotonic clock pauses during sleep, giving live sessions a chance
    to refresh their registrations after wake.
    """
    queued = session_queue()
    sessions = common.sessions() if queued else {}
    for key in list(gone):
        if key not in queued or sessions.get(key, {}).get("live"):
            del gone[key]
    for key, files in queued.items():
        s = sessions.get(key)
        if s and s["live"]:
            continue
        since = gone.setdefault(key, time.monotonic())
        if time.monotonic() - since < CLOSED_AFTER:
            continue
        title = queued_title(key, files, sessions)
        if not told(token, chat_id, f"⚠️ Message undelivered. Session “{title}” closed."):
            return
        for f in files:
            if common.sessions().get(key, {}).get("live"):
                break                            # The session returned and can claim the messages.
            f.unlink(missing_ok=True)
        del gone[key]


def upkeep(token, chat_id, gone):
    """Retry outgoing replies and clean up inboxes between polls."""
    sweep_outbox(token, chat_id)
    try:
        drop_expired(token, chat_id)
        drop_closed(token, chat_id, gone)
    except Exception as e:
        print(f"ccask_listen: inbox: {type(e).__name__}", file=sys.stderr)


def away_status():
    """Run ccask_away.py status as a subprocess and return its output if available."""
    try:
        script = str(pathlib.Path(__file__).with_name("ccask_away.py"))
        if common.WINDOWS:
            python = pathlib.Path(sys.executable)
            if python.name.lower() == "pythonw.exe":
                python = python.with_name("python.exe")
            res = subprocess.run([str(python), "-X", "utf8", "-B", script, "status"],
                                 capture_output=True, encoding="utf-8", timeout=10,
                                 creationflags=subprocess.CREATE_NO_WINDOW)
        else:
            res = subprocess.run([sys.executable, script, "status"], capture_output=True,
                                 text=True, timeout=10)
        return res.stdout.strip()
    except Exception:
        return ""


def ensure_menu(token):
    """Register the bot command menu when its command list changes."""
    try:
        if common.read_json(path("menu.json"), None) == BOT_COMMANDS:
            return
        common.call(token, "setMyCommands", {"commands": BOT_COMMANDS}, 20)
        common.call(token, "setChatMenuButton", {"menu_button": {"type": "commands"}}, 20)
        common.write_json(path("menu.json"), BOT_COMMANDS)
    except Exception:
        pass                                     # A later poller can retry.


# ---------- poller ----------

class Poller:
    """Read getUpdates under the shared lock and route messages to inboxes."""

    def __init__(self, token, chat_id):
        self.token = token
        self.chat_id = str(chat_id)
        self.offset = None
        self.routed = None
        self.backoff = None
        self.notes = set()
        self.unsaved = None                      # Last routed update pending a state write.
        self.errors = {}                         # Retry counts by update ID.
        self.fd = common.open_lock(common.shared_lock_path())

    def close(self):
        os.close(self.fd)

    # --- Telegram ---
    def api(self, method, payload, timeout=20):
        return common.call(self.token, method, payload, timeout)["result"]

    def quiet(self, method, payload):
        try:
            return self.api(method, payload)
        except Exception:
            return None

    def send(self, text, buttons=None):
        payload = {"chat_id": self.chat_id, "text": text}
        if buttons:
            payload["reply_markup"] = {"inline_keyboard": buttons}
        return self.api("sendMessage", payload)["message_id"]

    def edit(self, message_id, text):
        self.quiet("editMessageText", {"chat_id": self.chat_id, "message_id": message_id,
                                       "text": text, "reply_markup": {"inline_keyboard": []}})

    def ack(self, cq, text=None):
        payload = {"callback_query_id": cq.get("id")}
        if text:
            payload["text"] = text
        self.quiet("answerCallbackQuery", payload)

    # --- state ---
    def load_routed(self):
        st = common.read_json(path("routed.json"), {})
        try:
            if float(st["at"]) > time.time() - STATE_TTL:
                return int(st["update_id"])
        except Exception:
            pass
        return None

    def mark_routed(self, uid):
        self.routed = self.unsaved = uid
        try:
            common.write_json(path("routed.json"), {"update_id": uid, "at": time.time()})
            self.unsaved = None
        except OSError as e:                     # Keep the ID in memory if the write fails.
            print(f"ccask_listen: routed.json: {type(e).__name__}", file=sys.stderr)

    def pending(self):
        p = common.read_json(path("pending.json"), {})
        return p if isinstance(p, dict) else {}

    def save_pending(self, p):
        common.write_json(path("pending.json"), p)

    def current(self, known, sessions):
        cur = common.read_json(path("current.json"), {})
        if isinstance(cur, dict) and common.is_session(cur.get("project")):
            return cur["project"] if cur["project"] in sessions else None
        if (isinstance(cur, dict) and cur.get("project") in known
                and cur.get("at", 0) > time.time() - CURRENT_IDLE):
            return cur["project"]
        return None

    def set_current(self, project):
        common.write_json(path("current.json"), {"project": project, "at": time.time()})

    def transient(self):
        self.backoff = ERROR_PAUSE if self.backoff is None else min(MAX_BACKOFF, self.backoff * 2)
        return self.backoff

    # --- single poll ---
    def chunk(self, deadline):
        """Poll under the shared lock, returning the delay before the next attempt."""
        if not common.try_lock(self.fd):
            return LOCK_RETRY                    # ccask.py is waiting for a reply.
        self.notes = set()
        try:
            self.routed = self.load_routed()
            if self.unsaved is not None:
                self.routed = max(self.routed or 0, self.unsaved)
            if not self.drain_spool():
                return self.transient()
            self.expire()
            window = min(POLL_CHUNK, deadline - time.time())
            for entry in self.pending().values():
                window = min(window, entry.get("expires", 0) - time.time())
            window = max(1, int(window))
            payload = {"timeout": window}
            if self.offset is not None:
                payload["offset"] = self.offset
            try:
                res = self.api("getUpdates", payload, window + 15)
            except Exception as e:
                if common.http_code(e) in FATAL:
                    raise Fatal(FATAL[common.http_code(e)])
                return self.transient()
            self.backoff = None
            advanced = False
            for upd in res:
                if not self.handle(upd):
                    break                        # Retry this update after a temporary error.
                self.offset = upd["update_id"] + 1
                advanced = True
            if advanced:                         # Acknowledge before the poller might exit.
                self.quiet("getUpdates", {"offset": self.offset, "timeout": 0})
            return YIELD_GAP
        finally:
            common.unlock(self.fd)
            notify(self.token, self.chat_id, self.notes)   # One notice per poll.
            self.notes = set()

    def drain_spool(self):
        folder = common.spool_dir()
        if not folder.exists():
            return True
        files = [f for f in folder.glob("*.json") if uid_of(f) is not None]
        for f in sorted(files, key=uid_of):
            upd = common.read_json(f, None)
            if isinstance(upd, dict) and "update_id" in upd and not self.handle(upd):
                return False
            f.unlink(missing_ok=True)
        return True

    def owner(self, chat, sender):
        return (isinstance(chat, dict) and isinstance(sender, dict)
                and str(chat.get("id")) == self.chat_id == str(sender.get("id"))
                and chat.get("type", "private") == "private" and not sender.get("is_bot"))

    def handle(self, upd):
        """Process or skip an update, returning False to retry it later.

        Skip unexpected failures after the owner is told or ERROR_TRIES is reached.
        """
        uid = upd["update_id"]
        if not isinstance(uid, int) or (self.routed is not None and uid <= self.routed):
            return True                          # The update was already routed.
        try:
            if not self.dispatch(upd, uid):
                return False
        except Exception as e:
            at = traceback.extract_tb(e.__traceback__)[-1]
            print(f"ccask_listen: update {uid} failed with {type(e).__name__} "
                  f"({os.path.basename(at.filename)}:{at.lineno})", file=sys.stderr)
            self.errors[uid] = self.errors.get(uid, 0) + 1
            if not told(self.token, self.chat_id, "⚠️ Message undelivered due to a bot error. "
                        "Please send it again.") and self.errors[uid] < ERROR_TRIES:
                return False
        self.errors.pop(uid, None)
        self.mark_routed(uid)
        return True

    def dispatch(self, upd, uid):
        """Dispatch an update and return False on a temporary error."""
        cq = upd.get("callback_query")
        if isinstance(cq, dict):
            if self.owner((cq.get("message") or {}).get("chat"), cq.get("from")):
                if str(cq.get("data", "")).startswith("route:"):
                    self.on_tap(cq)
                else:
                    # ccask.py handles taps on active questions under the shared lock.
                    self.ack(cq, "Expired")
        elif isinstance(upd.get("message"), dict):
            msg = upd["message"]
            if self.owner(msg.get("chat"), msg.get("from")) and not self.on_message(msg, uid):
                return False
        return True

    def on_message(self, msg, uid):
        if common.number(msg.get("date")) < time.time() - MAX_AGE:
            self.notes.add("old")
            return True
        downloadable = telegram_files.has_attachment(msg)
        text, attach = msg.get("text"), downloadable
        if downloadable or not (isinstance(text, str) and text.strip()):
            text = msg.get("caption")
            attach = True
        text = text.strip() if isinstance(text, str) else ""
        if not (text or downloadable):
            self.notes.add("unsupported")
            return True
        item = {"update_id": uid, "message_id": msg.get("message_id"),
                "date": msg.get("date"), "text": text}
        if attach:
            item["has_attachment"] = True
        if downloadable:
            item["telegram_attachment"] = {kind: msg[kind] for kind in telegram_files.MEDIA if kind in msg}
        if any(k in msg for k in common.FORWARD_KEYS):
            item["forwarded"] = True
        return self.route(msg, item)

    def route(self, msg, item):
        known, live = known_projects()
        sessions = common.sessions()
        targets = [k for k, s in sessions.items() if s["live"]] + known
        current = self.current(known, sessions)
        cmd = COMMAND_RE.match(item["text"])
        if cmd and not item.get("forwarded") and not item.get("has_attachment"):
            return self.command((cmd.group(1) or cmd.group(2)).lower(), known, live, sessions,
                                current, cmd.group(3))

        reply = (msg.get("reply_to_message") or {}).get("message_id")
        entry = {}
        if reply is not None:
            with telegram_files.upload_lock(common.state_dir()):
                entry = common.sent_entry(reply)
        target = entry.get("project")
        if not isinstance(target, str):
            target = None
        if target and entry.get("mirror") and target not in known:
            target = None                        # A mirror from a session with no listener.
        # Replies with no known sender require an explicit address or recipient selection.
        foreign = reply is not None and not target
        if not target and not item.get("forwarded"):
            target, stripped = by_prefix(item["text"], known, sessions)
            if target:
                item["text"] = stripped
        # Keep the selected session as the target even when it is unavailable.
        if not target and not foreign and len(targets) == 1 and current in (None, targets[0]):
            target = targets[0]
        if not target and not foreign:
            target = current
            if target:
                self.set_current(target)         # Refresh the current selection.
        if target:
            try:
                return self.deliver(target, item, sessions, common.one_line(entry.get("title")))
            except telegram_files.FileError as e:
                return self.send_or_skip(f"⚠️ Attachment undelivered. {e}", None,
                                         "attachment") is not None
        if not targets:
            self.notes.add("nobody")
            return True
        return self.ask_whom(item, targets, live, sessions)

    def deliver(self, target, item, sessions, title=None):
        """Queue the message or report an unavailable session using the saved title.

        Return False if notifying the owner should be retried.
        """
        session_target = common.is_session(target)
        s = sessions.get(target) if session_target else None
        if session_target and (not s or not s["live"]):
            title = s["title"] if s else common.display_title(title, target)
            return self.send_or_skip(f"⚠️ Message undelivered. Session “{title}” is unavailable.",
                                     None, "undelivered") is not None
        uid = item["update_id"]
        inbox = common.inbox_dir(target) / f"{uid}.json"
        saved = None
        queued = None
        try:
            if "telegram_attachment" in item:
                if mark_path(uid).exists() or inbox.exists():
                    return True
                item = dict(item)
                saved = telegram_files.receive_file(self.token, item.pop("telegram_attachment"),
                                                    common.downloads_dir())
                caption = item["text"]
                text = telegram_files.attachment_text(saved, caption)
                if session_target:
                    hint = ("If the owner explicitly asks you to send a local file, use "
                            f"ccask_send.py --send-file PATH --session {target} to link replies here.")
                    text = f"{hint}\n\n{text}"
                item.update(file_path=str(saved), caption=caption, text=text)
                # Existing plugins interpret this inbox flag as a missing attachment.
                item.pop("has_attachment", None)
            if s:
                item = dict(item, expires=int(time.time()) + SESSION_MAX_AGE, session_title=s["title"])
            queued = put_inbox(target, item)
        finally:
            if saved is not None and (queued is False or
                                      (queued is None and not (inbox.exists() or mark_path(uid).exists()))):
                with suppress(OSError):
                    saved.unlink()
                    saved.parent.rmdir()
        if queued and s and s["state"] != "idle":
            self.quiet("sendMessage", {
                "chat_id": self.chat_id,
                "text": f"💬 “{s['title']}” is waiting for your reply in the app. Your message "
                        f"will be delivered after you reply." if s["state"] == "waiting" else
                        f"⏳ “{s['title']}” is busy. Your message will be delivered when it is free."})
        return True

    def buttons(self, menu_id, targets, live, sessions, current=None):
        rows = []
        for i, p in enumerate(targets):
            s = sessions.get(p)
            text = short(f"{ICONS[s['state']]} {label(s)}" if s else common.display_title(p, "Project"), BUTTON_LIMIT)
            if p == current:
                text = "✅ " + text
            if not s and p not in live:
                text += " ⏸"
            rows.append([{"text": text, "callback_data": f"route:{menu_id}:{i}"}])
        return rows

    def send_or_skip(self, text, buttons, what):
        """Return the message ID, None on a temporary error, or False on permanent failure."""
        try:
            return self.send(text, buttons)
        except Exception as e:
            if common.is_permanent(e):
                print(f"ccask_listen: error={what}_send_failed http={common.http_code(e)}",
                      file=sys.stderr)
                return False
            return None

    def ask_whom(self, item, targets, live, sessions):
        p = self.pending()
        if any(e.get("item", {}).get("update_id") == item["update_id"] for e in p.values()):
            return True                          # A prior attempt already prompted the owner.
        menu_id = os.urandom(4).hex()
        mid = self.send_or_skip(f"Who should receive this?\n\n{preview(item)}",
                                self.buttons(menu_id, targets, live, sessions), "ask")
        if mid is None:
            return False
        if mid is False:
            return True                          # Let the queue advance on permanent failures.
        p[menu_id] = {"kind": "ask", "item": item, "projects": targets,
                      "titles": self.titles(targets, sessions), "message_id": mid,
                      "expires": time.time() + ASK_TTL}
        self.save_pending(p)
        return True

    def titles(self, targets, sessions):
        return [sessions[t]["title"] if t in sessions else common.display_title(t, "Project") for t in targets]

    def state_text(self, target, sessions):
        s = sessions.get(target)
        return STATES[s["state"]] if s and s["live"] else "unavailable"

    def command(self, name, known, live, sessions, current, arg=None):
        """Answer a bot command and return False if it needs a retry."""
        alive = [k for k, s in sessions.items() if s["live"]]
        if name in ("sessions", "chats", "s"):
            return self.sessions_menu(known, live, sessions, alive, current)
        if name in ("session", "chat"):
            if common.is_session(current):
                text = (f"Current session · {sessions[current]['title']}\n"
                        f"Status · {self.state_text(current, sessions)}")
            elif not known and not alive:
                text = NO_SESSIONS
            elif not known and len(alive) == 1:
                text = (f"Only one session is open. Unaddressed messages go to {sessions[alive[0]]['title']}.\n"
                        f"Status · {self.state_text(alive[0], sessions)}")
            elif current:
                text = f"Current session · {common.display_title(current, 'Project')}"
            elif len(known) == 1 and not alive:
                text = ("Only one session is listening. "
                        f"Unaddressed messages go to {common.display_title(known[0], 'Project')}.")
            else:
                text = "Choose a current session with /sessions."
        elif name == "status":
            text = "\n".join(self.session_lines(known, live, sessions, alive, current))
            text += "\n\nNotifications · " + ("on" if common.notify_on() else "off")
            away = away_status()
            if away:
                text += "\n" + away
        elif name == "notify":
            text = self.notify_command((arg or "").lower())
        else:                                    # help, start
            text = HELP
        return self.send_or_skip(text, None, name) is not None

    def notify_command(self, arg):
        """Save an explicit /notify on or off setting and return the reply."""
        if arg in ("on", "off"):
            common.write_json(common.notify_path(), {"on": arg == "on"})
        elif arg:
            return NOTIFY_USAGE
        return NOTIFY_TEXTS[common.notify_on()]

    def session_lines(self, known, live, sessions, alive, current):
        if not known and not alive:
            return [NO_SESSIONS]
        lines = []
        if alive:
            lines.append("Open sessions")
        for k in alive:
            s = sessions[k]
            age = lasted(s["since"])
            lines.append(f"{'✅ ' if k == current else ''}{ICONS[s['state']]} {label(s)} — "
                         f"{STATES[s['state']]}{', ' + age if age else ''}")
        if alive and known:
            lines.append("")
        if known:
            lines.append("Sessions listening on Telegram")
        return lines + [
            f"{'✅' if p == current else '·'} {common.display_title(p, 'Project')}"
            f"{'' if p in live else ' (busy, ⏸)'}"
            for p in known]

    def sessions_menu(self, known, live, sessions, alive, current):
        targets = alive + known
        if not targets:
            return self.send_or_skip(NO_SESSIONS, None, "sessions") is not None
        menu_id = os.urandom(4).hex()
        lines = self.session_lines(known, live, sessions, alive, current)
        lines.append("")
        lines.append("Tap a session to send unaddressed messages there.")
        mid = self.send_or_skip("\n".join(lines),
                                self.buttons(menu_id, targets, live, sessions, current),
                                "sessions")
        if mid is None:
            return False
        if mid is not False:
            p = self.pending()
            p[menu_id] = {"kind": "pick", "projects": targets,
                          "titles": self.titles(targets, sessions), "message_id": mid,
                          "expires": time.time() + MENU_TTL}
            self.save_pending(p)
        return True

    def on_tap(self, cq):
        try:
            _, menu_id, idx = cq["data"].split(":", 2)
            idx = int(idx)
        except Exception:
            self.ack(cq, "Expired")
            return
        p = self.pending()
        entry = p.pop(menu_id, None)
        if not entry or not 0 <= idx < len(entry["projects"]):
            self.ack(cq, "Expired")
            return
        self.ack(cq)
        project = entry["projects"][idx]
        title = common.display_title(entry.get("titles", entry["projects"])[idx], "Project")
        sessions = common.sessions()
        if common.is_session(project) and not sessions.get(project, {}).get("live"):
            if entry["kind"] == "ask":
                self.edit(entry["message_id"],
                          f"⚠️ Message undelivered. Session “{title}” is unavailable.\n\n"
                          f"{preview(entry['item'])}")
            else:
                self.edit(entry["message_id"], f"⚠️ Session “{title}” is unavailable. Use /sessions.")
            self.save_pending(p)
            return
        self.set_current(project)
        if entry["kind"] == "ask":
            try:
                self.deliver(project, entry["item"], sessions)
            except telegram_files.FileError as e:
                self.save_pending(p)
                self.edit(entry["message_id"], f"⚠️ Attachment undelivered. {e}")
                return
        self.save_pending(p)                     # Save after delivery so failures can retry the tap.
        if entry["kind"] == "ask":
            self.edit(entry["message_id"],
                      f"➡️ {title}\n\n{preview(entry['item'])}\n\n"
                      f"Unaddressed messages will now go to {title}.")
        elif common.is_session(project):
            self.edit(entry["message_id"], f"✅ Session selected · {title} "
                                           f"({self.state_text(project, sessions)})")
        else:
            self.edit(entry["message_id"], f"✅ Session selected · {title}")

    def expire(self):
        p = self.pending()
        now = time.time()
        gone = [k for k, e in p.items() if e.get("expires", 0) <= now]
        if not gone:
            return
        for k in gone:
            e = p.pop(k)
            if e.get("kind") == "ask":
                self.edit(e["message_id"], f"⌛️ Message undelivered. The recipient picker "
                                           f"timed out after 2 minutes.\n\n{preview(e['item'])}")
                self.quiet("sendMessage", {"chat_id": self.chat_id,
                                           "text": "⌛️ Message undelivered. Send it again using "
                                                   "“project: message” or choose a session with /sessions."})
            else:
                self.edit(e["message_id"], "The menu expired. Send /sessions again.")
        self.save_pending(p)


# ---------- listener ----------

def run(project, timeout, token, chat_id):
    """Wait for a project message, returning a dict or None on timeout."""
    deadline = time.time() + timeout
    notify(token, chat_id, tidy())
    reg = register(project)
    poller = None
    poller_fd = common.open_lock(path("poller.lock"))
    try:
        while True:
            item, dropped = take_inbox(project)
            if dropped:
                notify(token, chat_id, {"old"})
            if item:
                return item
            if time.time() >= deadline:
                return None
            if poller is None and common.try_lock(poller_fd):
                poller = Poller(token, chat_id)
                ensure_menu(token)
            pause = poller.chunk(deadline) if poller else INBOX_CHECK
            if poller and has_inbox(project):
                continue                         # Check the new inbox entry immediately.
            sleep_until(pause, deadline)
    finally:
        if poller:
            poller.close()
        os.close(poller_fd)                      # Closing releases poller.lock.
        unregister(reg, project)


def serve(token, chat_id):
    """Run the persistent poller until Fatal or SystemExit is raised."""
    notify(token, chat_id, tidy())
    reg = common.listeners_dir() / f"{os.getpid()}-daemon.json"
    common.write_json(reg, {"pid": os.getpid(), "start": common.proc_start(os.getpid()),
                            "started": time.time()})
    poller, gone = None, {}
    poller_fd = common.open_lock(path("poller.lock"))
    try:
        while not common.try_lock(poller_fd):
            upkeep(token, chat_id, gone)
            time.sleep(LOCK_RETRY)               # A listener still owns the poller lock.
        poller = Poller(token, chat_id)
        ensure_menu(token)
        menu_at = tidy_at = time.time()
        while True:
            upkeep(token, chat_id, gone)
            time.sleep(poller.chunk(float("inf")))
            if time.time() - menu_at >= MENU_RETRY:
                ensure_menu(token)               # Skip registration if the marker is current.
                menu_at = time.time()
            if time.time() - tidy_at >= TIDY_EVERY:
                notify(token, chat_id, tidy())
                tidy_at = time.time()
    finally:
        if poller:
            poller.close()
        os.close(poller_fd)
        reg.unlink(missing_ok=True)


def result(project, item):
    res = {"from": "telegram", "project": project, "text": item["text"],
           "message_id": item.get("message_id"), "date": item.get("date")}
    if item.get("has_attachment") or "file_path" in item:
        res["has_attachment"] = True
    if "file_path" in item:
        res.update(file_path=item["file_path"], caption=item.get("caption", ""))
    if item.get("forwarded"):
        res["forwarded"] = True
        res["note"] = FORWARD_NOTE
    return res


def main(argv=None, out=None):
    out = out or sys.stdout
    parser = argparse.ArgumentParser(description="Wait for a Telegram message from the owner.")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    parser.add_argument("--project", default="")
    parser.add_argument("--daemon", action="store_true",
                        help="run a persistent poller without a project (for LaunchAgent)")
    parser.add_argument("--version", action="version", version=common.VERSION)
    args = parser.parse_args(argv)
    project = common.project_name(args.project)

    try:
        token, chat_id = common.load_config()
    except common.ConfigError as e:
        print(f"ccask_listen: {e}", file=sys.stderr)
        if not args.daemon:
            emit(out, {"from": "telegram", "project": project, "text": None, "error": "config"})
        return 1

    try:
        if args.daemon:
            serve(token, chat_id)                # Exits by raising an exception.
        item = run(project, args.timeout, token, chat_id)
    except Fatal as e:
        print(f"ccask_listen: error={e} — Telegram polling stopped",
              file=sys.stderr)
        if not args.daemon:
            emit(out, {"from": "telegram", "project": project, "text": None, "error": str(e)})
        elif str(e) != "conflict":
            return 0                             # Prevent LaunchAgent from restarting on permanent errors.
        return 3
    if item is None:
        emit(out, {"from": "telegram", "project": project, "text": None})
    else:
        emit(out, result(project, item))
    return 0


if __name__ == "__main__":
    if common.WINDOWS:
        common.fcntl.ensure_stdio()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))   # Allow registration cleanup.
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
