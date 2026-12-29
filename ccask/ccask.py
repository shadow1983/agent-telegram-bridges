#!/usr/bin/env python3
"""Forward Claude Code questions and messages to Telegram.

The hook handles three events identified by hook_event_name.
  * PreToolUse / AskUserQuestion sends a question with buttons and returns the
    answer to Claude Code.
  * Stop mirrors Claude's final message for the turn.
  * Notification mirrors requests for input.

Questions go to Telegram while the user is away (a manual override via
ccask_away.py on or auto_away_idle_min minutes of macOS inactivity measured
with ioreg). The installer sets a 5-minute threshold. The hook uses 30 minutes
if the setting is omitted. Set it to 0 to disable automatic away mode.
Otherwise, questions go to the terminal.

Stop and Notification events from live ccask-bridge sessions are mirrored
regardless of away mode when notifications are enabled. The /notify command
updates notify.json, which defaults to enabled. When notifications are off or
the session is unregistered (such as a one-off claude -p invocation), mirrors
are sent while the user is away. A detached child sends the mirror so the
hook can return immediately, even without a connection.

Turns started in Telegram use the same question and notification routing as
manual away mode. The module sends the reply itself, so the hook skips Stop
events during and immediately after the turn.

In automatic mode, the hook sends a pending question back to the terminal
when the user returns. In manual mode, it keeps waiting for the Telegram reply.
The hook also leaves the question to the terminal if configuration is
missing or incomplete, the bot lock is unavailable before the deadline, or
Telegram is unreachable or receives no reply in time. Errors exit silently
with code 0 so the Claude Code session can continue.
"""

from contextlib import closing
import fcntl
import hashlib
import json
import os
import pathlib
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request

import ccask_common as common
from telegram_content import DEFAULT_TITLE, _body, decision_text, format_notification, public_item, safe_title

CONFIG = common.config_path()
LOCK = common.shared_lock_path()
# Listener registrations and the spool used to hand off updates.
LISTENERS = CONFIG.parent / "listeners"
SPOOL = CONFIG.parent / "spool"
SEEN = CONFIG.parent / "seen.json"
SESSIONS = CONFIG.parent / "sessions"     # ccask-bridge registrations.
SENT = CONFIG.parent / "sent.json"        # Message senders for reply routing.
NOTIFY = CONFIG.parent / "notify.json"    # /notify off writes {"on": false}.
EVENTS = CONFIG.parent / "hook-events.sqlite3"
EVENT_LIMIT = 4096
SENT_TTL = 3 * 24 * 3600
SESSION_LIVE = 60         # Maximum heartbeat age, as in ccask_common.py.
LISTENER_GRACE = 15 * 60  # Retain updates for recently exited listeners.
VERSION = "ccask 3.1 (2026-12-26)"
AWAY = common.bridge_home() / ".claude" / "hooks" / ".ccask-away"
API = "https://api.telegram.org/bot{token}/{method}"
IOREG = "/usr/sbin/ioreg"
POLL_CHUNK = 25          # Seconds per Telegram long poll.
AUTO_POLL_CHUNK = 10     # Check for the user's return more often in auto mode.
BUTTON_LIMIT = 40        # Maximum characters in a button label.
AUTO_IDLE_MIN = 30       # Default idle threshold in minutes (auto_away_idle_min).
RETURN_IDLE_SEC = 60     # Shorter idle time means the user has returned.
MIRROR_TIMEOUT = 10      # Seconds allowed to send a mirror.
TG_LIMIT = 4096          # Telegram message limit in UTF-16 code units.
ELLIPSIS = "…"           # Marks a truncated message.
TRANSCRIPT_TAIL = 200 * 1024   # Bytes to read from the end of the transcript.
ACTIONABLE_NOTIFICATIONS = {"elicitation_dialog", "elicitation_url_dialog"}
REJECTED_SEND_CODES = {400, 401, 403, 404, 413, 414, 429}
AUTOMATIC_INPUT = re.compile(
    r"<(task-notification|local-command-(?:stdout|stderr|caveat)|command-(?:name|message|args)|"
    r"system-reminder|hook-(?:output|feedback))\b[^>]*>.*?(?:</\1\s*>|\Z)", re.I | re.S,
)

FORCED = "forced"
AUTO = "auto"


def bail():
    """Leave the question to the terminal."""
    sys.exit(0)


class Returned(Exception):
    """The user returned to the computer while the hook was waiting."""


class MessageRejected(Exception):
    """Telegram explicitly rejected the message."""


def idle_seconds():
    """Return seconds of keyboard and mouse inactivity on macOS, or None if unknown."""
    try:
        out = subprocess.run(
            [IOREG, "-c", "IOHIDSystem"],
            capture_output=True, text=True, timeout=3,
        ).stdout
        found = re.findall(r'"HIDIdleTime"\s*=\s*(\d+)', out)
        return min(int(ns) for ns in found) / 1e9
    except Exception:
        return None


def auto_threshold_sec(cfg):
    """Return the automatic idle threshold in seconds, or 0 if disabled."""
    try:
        minutes = float(cfg.get("auto_away_idle_min", AUTO_IDLE_MIN))
    except Exception:
        minutes = AUTO_IDLE_MIN
    return minutes * 60 if minutes > 0 else 0


def forced_away():
    """Return whether the manual away override is still active."""
    try:
        until = float(AWAY.read_text().strip())
    except Exception:
        return False
    if until < time.time():
        AWAY.unlink(missing_ok=True)
        return False
    return True


def away_state(cfg):
    """Return FORCED, AUTO, or None when the user is at the computer."""
    if forced_away():
        return FORCED
    threshold = auto_threshold_sec(cfg)
    if threshold:
        idle = idle_seconds()
        if idle is not None and idle >= threshold:
            return AUTO
    return None


def came_back():
    """Return whether the keyboard or mouse was used recently."""
    idle = idle_seconds()
    return idle is not None and idle < RETURN_IDLE_SEC


def notify_on():
    """Return whether notifications are on, defaulting to on if reading fails."""
    try:
        return json.loads(NOTIFY.read_text())["on"] is not False
    except Exception:
        return True


def never():
    return False


def wait_for_lock(fd, deadline, should_abort=never):
    """Wait for exclusive access to the bot."""
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            if time.time() >= deadline or should_abort():
                return False
            time.sleep(2)


def proc_start(pid):
    """Return the process start time as in ccask_common.py, or None if unknown."""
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
    """Check that the PID is live and still belongs to the registered process."""
    if not isinstance(info, dict) or "start" not in info:
        return False
    try:
        os.kill(int(info["pid"]), 0)
    except PermissionError:
        pass
    except Exception:
        return False
    if info["start"] is None:
        return True
    now = proc_start(info["pid"])
    return now is None or now == info["start"]


def listeners_running():
    """Check for live or recently exited listeners, and remove dead registrations.

    A listener can exit after each message and restart within LISTENER_GRACE.
    """
    found = False
    try:
        for reg in LISTENERS.glob("*.json"):
            try:
                info = json.loads(reg.read_text())
            except Exception:
                info = None
            if registration_live(info):
                found = True
            else:
                reg.unlink(missing_ok=True)
    except Exception:
        pass
    if found:
        return True
    try:
        seen = json.loads(SEEN.read_text())
        return any(isinstance(t, (int, float)) and t > time.time() - LISTENER_GRACE
                   for t in seen.values())
    except Exception:
        return False


def spool(upd):
    """Save updates unrelated to the question for listeners to handle."""
    try:
        SPOOL.mkdir(parents=True, exist_ok=True, mode=0o700)
        uid = int(upd["update_id"])
        tmp = SPOOL / f".{uid}.{os.getpid()}.tmp"
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(upd, f, ensure_ascii=False)
        os.replace(tmp, SPOOL / f"{uid}.json")
    except Exception:
        pass


def from_owner(upd, chat_id):
    message = upd.get("message")
    sender = message.get("from") if isinstance(message, dict) else None
    callback = upd.get("callback_query")
    if isinstance(callback, dict):
        message = callback.get("message")
        sender = callback.get("from")
    chat = message.get("chat") if isinstance(message, dict) else None
    return (isinstance(chat, dict) and isinstance(sender, dict)
            and str(chat.get("id")) == str(chat_id) == str(sender.get("id")))


def clip(text, limit=TG_LIMIT):
    """Keep the start of the message and add an ellipsis if it exceeds Telegram's limit."""
    raw = text.encode("utf-16-le", errors="surrogatepass")
    if len(raw) <= limit * 2:
        return text
    return raw[: (limit - 1) * 2].decode("utf-16-le", errors="ignore") + ELLIPSIS


class Bot:
    def __init__(self, token, chat_id, poll_chunk=POLL_CHUNK):
        self.token = token
        self.chat_id = chat_id
        self.poll_chunk = poll_chunk
        self.offset = None

    def call(self, method, payload, timeout):
        req = urllib.request.Request(
            API.format(token=self.token, method=method),
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.load(resp)

    def send(self, text, keyboard=None, timeout=20):
        payload = {"chat_id": self.chat_id, "text": text}
        if keyboard:
            payload["reply_markup"] = {"inline_keyboard": keyboard}
        try:
            response = self.call("sendMessage", payload, timeout)
        except urllib.error.HTTPError as exc:
            if exc.code in REJECTED_SEND_CODES:
                raise MessageRejected() from exc
            raise
        if response.get("ok") is False:
            raise MessageRejected()
        return response["result"]["message_id"]

    def edit(self, message_id, text, keyboard=None):
        payload = {
            "chat_id": self.chat_id,
            "message_id": message_id,
            "text": text,
            "reply_markup": {"inline_keyboard": keyboard or []},
        }
        try:
            self.call("editMessageText", payload, 20)
        except Exception:
            pass

    def ack(self, callback_id):
        try:
            self.call("answerCallbackQuery", {"callback_query_id": callback_id}, 10)
        except Exception:
            pass

    def drain(self):
        """Skip earlier updates so stale button taps cannot answer a new question.

        If listeners exist, spool the owner's queued messages and routing taps.
        """
        listening = listeners_running()
        payload = {"timeout": 0} if listening else {"offset": -1, "timeout": 0}
        response = self.call("getUpdates", payload, 20)
        updates = response.get("result")
        if response.get("ok") is not True or not isinstance(updates, list):
            raise ValueError("Telegram getUpdates failed before the question")
        if listening:
            for upd in updates:
                if not from_owner(upd, self.chat_id):
                    continue
                if "message" in upd or str(
                        upd.get("callback_query", {}).get("data", "")).startswith("route:"):
                    spool(upd)
        if updates:
            self.offset = updates[-1]["update_id"] + 1

    def confirm(self):
        """Acknowledge processed updates when listeners could see the reply again."""
        if self.offset is None or not listeners_running():
            return
        try:
            self.call("getUpdates", {"offset": self.offset, "timeout": 0}, 20)
        except Exception:
            pass

    def poll(self, deadline, should_abort=never):
        """Yield owner updates until the deadline.

        Raise Returned if should_abort() is true before a poll.
        """
        while time.time() < deadline:
            if should_abort():
                raise Returned()
            window = min(self.poll_chunk, max(1, int(deadline - time.time())))
            payload = {"timeout": window}
            if self.offset is not None:
                payload["offset"] = self.offset
            try:
                res = self.call("getUpdates", payload, window + 15)["result"]
            except Exception:
                time.sleep(3)
                continue
            for upd in res:
                self.offset = upd["update_id"] + 1
                if from_owner(upd, self.chat_id):
                    yield upd


def render(question, chosen, project):
    """Render a question and its options."""
    lines = []
    if isinstance(question.get("header"), str) and question["header"]:
        lines.append(question["header"])
        lines.append("")
    lines.append(question["question"])
    lines.append("")
    for i, opt in enumerate(question["options"]):
        lines.append(f"{'☑' if i in chosen else '·'} {opt['label']}")
        if opt.get("description"):
            lines.append(f"   {opt['description']}")
    lines.append("")
    if question.get("multiSelect"):
        lines.append("Select as many options as you need, then tap Done.")
    lines.append("✍️ Use Reply on this message to send your own answer.")
    return format_notification(project, "decision", "\n".join(lines), provider="Claude")


def keyboard_for(question, nonce, chosen):
    rows = []
    for i, opt in enumerate(question["options"]):
        label = opt["label"]
        if len(label) > BUTTON_LIMIT:
            label = label[: BUTTON_LIMIT - 1] + "…"
        if question.get("multiSelect"):
            label = ("☑ " if i in chosen else "☐ ") + label
        rows.append([{"text": label, "callback_data": f"{nonce}:{i}"}])
    if question.get("multiSelect"):
        rows.append([{"text": "✅ Done", "callback_data": f"{nonce}:done"}])
    return rows


# Keep these in sync with ccask_listen.py. Both scripts can run independently.
COMMAND_RE = re.compile(r"\s*/(?:(sessions|session|chats|chat|status|help|start|s)(?:@\S+)?"
                        r"|(notify)(?:@\S+)?(?:\s+(.*?))?)\s*$", re.I | re.S)
FORWARD_KEYS = ("forward_origin", "forward_from", "forward_from_chat",
                "forward_sender_name", "forward_date", "via_bot")


def close_question(bot, msg_id, project, question, icon, status, answer=""):
    title = safe_title(project)
    if title == DEFAULT_TITLE:
        title = "Claude chat"
    prompt, _ = _body(question["question"], question=True)
    answer, _ = _body(answer, question=True)
    text = f"{icon} {title} · {status}"
    if prompt:
        text += f"\n\n{prompt}"
    if answer:
        text += f"\n\n➡️ {answer}"
    bot.edit(msg_id, clip(text))


def ask(bot, question, deadline, project, should_abort=never, claim=()):
    """Ask one question and return the answer, or None if the wait ended first."""
    nonce = os.urandom(4).hex()
    chosen = set()
    options = question["options"]
    option_indices = {str(i): i for i in range(len(options))}
    try:
        msg_id = bot.send(render(question, chosen, project), keyboard_for(question, nonce, chosen))
    except MessageRejected:
        release_event(claim)
        raise

    def finish(text):
        close_question(bot, msg_id, project, question, "✅", "Answer accepted", text)
        return text

    try:
        for upd in bot.poll(deadline, should_abort):
            message = upd.get("message")
            if isinstance(message, dict):
                raw_text = message.get("text")
                text = raw_text.strip() if isinstance(raw_text, str) else ""
                reply = message.get("reply_to_message")
                forwarded = any(k in message for k in FORWARD_KEYS)
                if (text and not forwarded and not COMMAND_RE.match(text)
                        and isinstance(reply, dict) and reply.get("message_id") == msg_id):
                    return finish(text)
                if (text or forwarded) and listeners_running():
                    spool(upd)
                continue

            cq = upd.get("callback_query")
            if not cq:
                continue
            data = cq.get("data")
            bot.ack(cq["id"])
            if not isinstance(data, str):
                continue
            if data.startswith("route:"):
                if listeners_running():
                    spool(upd)              # Let the listener handle its routing tap.
                continue
            prefix, _, key = data.partition(":")
            if prefix != nonce or cq["message"].get("message_id") != msg_id:
                continue                    # The tap belongs to a different question.

            if key == "done":
                if not chosen:
                    continue
                return finish(", ".join(options[i]["label"] for i in sorted(chosen)))

            idx = option_indices.get(key)
            if idx is None:
                continue
            if not question.get("multiSelect"):
                return finish(options[idx]["label"])
            chosen.symmetric_difference_update({idx})
            bot.edit(msg_id, render(question, chosen, project), keyboard_for(question, nonce, chosen))
    except Returned:
        close_question(bot, msg_id, project, question, "⌨️", "Question moved to the terminal")
        return None

    close_question(bot, msg_id, project, question, "⌛️", "Timed out. Question moved to the terminal")
    return None


def answer_questions(bot, questions, project, wait, should_abort, claim):
    """Ask PreToolUse questions in Telegram and return answers to Claude Code."""
    try:
        LOCK.parent.mkdir(parents=True, exist_ok=True)
        lock_fd = os.open(str(LOCK), os.O_CREAT | os.O_RDWR, 0o600)
        acquired = wait_for_lock(lock_fd, time.time() + wait, should_abort)
    except OSError:
        release_event(claim)
        raise
    if not acquired:
        release_event(claim)
        bail()                          # The lock wait expired or the user returned.

    # The configured answer timeout begins when the bot lock is acquired.
    deadline = time.time() + wait

    try:
        bot.drain()
    except Exception:
        release_event(claim)
        raise

    answers = {}
    for question in questions:
        answer = ask(bot, question, deadline, project, should_abort, claim)
        claim = ()                      # The first question was already shown.
        if answer is None:
            bail()                      # The terminal handles the entire question set.
        answers[question["question"]] = answer

    bot.confirm()
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
            "updatedInput": {"answers": answers},
        }
    }, ensure_ascii=False))


def block_text(content):
    """Read text from message.content, which can be a string or a list of blocks."""
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts = [b.get("text", "") for b in content
             if isinstance(b, dict) and b.get("type") == "text"
             and isinstance(b.get("text"), str)]
    return "\n\n".join(p.strip() for p in parts if p.strip())


def field(obj, *keys):
    for key in keys:
        value = obj.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def secondary(record):
    path = record.get("transcript_path") or record.get("transcriptPath")
    if isinstance(path, str):
        path = pathlib.PurePath(path)
        if "subagents" in path.parts or path.name.startswith("agent-"):
            return True
    return bool(record.get("isSidechain") or record.get("is_sidechain") or any(
        record.get(key) for key in (
            "agent_id", "agentId", "agent_transcript_path", "agentTranscriptPath",
            "subagent_id", "subagentId", "parent_session_id", "parentSessionId",
            "parent_agent_id", "parentAgentId",
        )
    ))


def transcript_turn(event, direct):
    """Return the last visible turn, its key, and whether it ran in the background."""
    prompt_id = field(event, "prompt_id", "promptId", "turn_id", "turnId")
    session = field(event, "session_id", "sessionId")
    path = field(event, "transcript_path", "transcriptPath")
    if not path:
        return "", "", False
    try:
        with open(os.path.expanduser(path), "rb") as f:
            f.seek(0, os.SEEK_END)
            start = max(0, f.tell() - TRANSCRIPT_TAIL)
            f.seek(start)
            if start:
                f.readline()
            lines = f.read(TRANSCRIPT_TAIL).splitlines()
    except OSError:
        return "", "", False

    final, message_id, child_echo = "", "", False
    for line in reversed(lines):
        try:
            rec = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(rec, dict) or rec.get("type") not in {"user", "assistant"}:
            continue
        message = rec.get("message")
        if not isinstance(message, dict):
            continue
        text = block_text(message.get("content"))
        other = field(rec, "sessionId", "session_id")
        if not public_item(rec) or secondary(rec) or (session and other and session != other):
            child_echo |= bool(direct and text == direct)
            continue
        record_prompt = field(rec, "prompt_id", "promptId", "turn_id", "turnId")
        if prompt_id and record_prompt and prompt_id != record_prompt:
            break                   # The transcript may lag behind the hook event.
        if rec["type"] == "assistant" and not final:
            content = message.get("content")
            invoked_tool = isinstance(content, list) and any(
                isinstance(block, dict) and block.get("type") == "tool_use" for block in content
            )
            is_final = not rec.get("isMeta") and not invoked_tool and message.get("stop_reason") in (
                None, "end_turn", "stop_sequence",
            )
            if text and (not direct or text == direct):
                if is_final:
                    final, message_id = text, field(message, "id") or field(rec, "uuid")
                elif direct and (not prompt_id or record_prompt == prompt_id):
                    child_echo = True
        elif rec["type"] == "user" and text:
            human = not rec.get("isMeta") and bool(AUTOMATIC_INPUT.sub("", text).strip())
            if direct and not final:
                same_prompt = bool(prompt_id and record_prompt == prompt_id)
                return "", "", child_echo or (same_prompt and not human)
            if not human and (not prompt_id or record_prompt == prompt_id or direct):
                return "", "", True
            identity = record_prompt or field(rec, "uuid", "timestamp") or message_id
            return final, identity, child_echo and not final
    return final, message_id, child_echo and not final


def claim_event(event, kind, identity, text):
    """Claim the event across concurrent hooks. The database stores only hashes."""
    session = field(event, "session_id", "sessionId", "transcript_path", "transcriptPath")
    if not session:
        return ()                     # Legacy hooks lack a session identity for deduplication.
    if kind == "PreToolUse":
        tool = field(event, "tool_use_id", "toolUseId")
        if tool:
            identity = tool
    digest = hashlib.sha256(text.encode("utf-8", errors="surrogatepass")).hexdigest()
    parts = [session, kind, identity]
    if identity and kind == "Notification":
        parts.extend([field(event, "notification_type"), digest])
    elif identity and kind == "PreToolUse" and not tool:
        parts.append(digest)
    key = hashlib.sha256(json.dumps(parts).encode()).hexdigest()
    marker = "" if identity else digest
    now = time.time()
    fd = os.open(EVENTS, os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb") as f:
        if os.fstat(f.fileno()).st_mode & 0o077:
            raise ValueError("Notification state must be private")
    with closing(sqlite3.connect(EVENTS, timeout=2)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS events (key TEXT UNIQUE, digest TEXT NOT NULL, at REAL NOT NULL)")
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute("SELECT digest,at FROM events WHERE key=?", (key,)).fetchone()
        if previous is not None and previous[0] == marker and (identity or now - previous[1] < SESSION_LIVE):
            return None
        claim = (key, marker, now)
        db.execute("INSERT OR REPLACE INTO events VALUES (?,?,?)", claim)
        db.execute("DELETE FROM events WHERE rowid <= (SELECT max(rowid) FROM events) - ?", (EVENT_LIMIT,))
    return claim


def release_event(claim):
    if claim:
        with closing(sqlite3.connect(EVENTS, timeout=2)) as db, db:
            db.execute("DELETE FROM events WHERE key=? AND digest=? AND at=?", claim)


def question_body(questions):
    text = decision_text(questions)
    if text is None:
        return None
    for question in questions:
        options = question.get("options")
        if not isinstance(question.get("question"), str) or not isinstance(options, list) or any(
            not isinstance(option, dict) or not isinstance(option.get("label"), str) for option in options
        ):
            return None
        for value in [question["question"], *(option["label"] for option in options)]:
            visible, omitted = _body(value, question=True)
            if not visible or omitted:
                return None          # A button would expose the original label.
    return text


def mirror(bot, text):
    """Send a one-way mirror without queuing or waiting for a reply."""
    return bot.send(clip(text), timeout=MIRROR_TIMEOUT)


def mirror_detached(bot, text, event, project, claim):
    """Run mirror() and remember() in a detached child so the hook can return.

    Fall back to the current process if fork fails.
    """
    try:
        pid = os.fork()
    except OSError:
        pid = None
    if pid:
        return
    try:
        if pid == 0:
            try:
                os.setsid()
                null = os.open(os.devnull, os.O_RDWR)
                for fd in (0, 1, 2):        # Let Claude Code stop waiting on inherited streams.
                    os.dup2(null, fd)
            except OSError:
                release_event(claim)
                return
        try:
            message_id = mirror(bot, text)
        except MessageRejected:
            release_event(claim)
            return
        remember(message_id, event, project)
    finally:
        if pid == 0:
            os._exit(0)


def registration(event):
    """Return the live module registration for this session, or an empty dict."""
    try:
        info = json.loads((SESSIONS / f"{event['session_id']}.json").read_text())
        return info if abs(time.time() - info["heartbeat"]) <= SESSION_LIVE else {}
    except Exception:
        return {}


def telegram_turn(event, grace=False):
    """Check for a turn started in Telegram, optionally including tg_turn_until."""
    info = registration(event)
    try:
        return info.get("tg_turn") is True or (
            grace and time.time() < info.get("tg_turn_until", 0))
    except Exception:
        return False


def one_line(info, field):
    """Read a registration string on one line, defaulting to an empty string."""
    value = info.get(field)
    if not isinstance(value, str):
        return ""
    return " ".join(value.encode("utf-8", "ignore").decode().split())


def remember(message_id, event, project):
    """Record the sender in sent.json so replies reach this session.

    Share the format and lock used by ccask_common.record_sent. If the lock is
    busy, the bot can prompt for a recipient on reply. A mirror can come from a
    project without a Telegram listener.
    """
    try:
        info = registration(event)
        if info:
            entry = {"project": "s-" + str(event["session_id"])[:8]}
            title = one_line(info, "title")
            if title:
                entry["title"] = title
        else:
            name = re.sub(r"[^\w.-]", "_", project.strip())
            if not name.strip("."):
                return
            entry = {"project": "_" + name[1:] if name[0] == "." else name, "mirror": True}
        now = time.time()
        fd = os.open(str(SENT.with_name("sent.lock")), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                sent = json.loads(SENT.read_text())
            except Exception:
                sent = {}
            sent = {k: v for k, v in sent.items()
                    if isinstance(v, dict) and v.get("at", 0) > now - SENT_TTL}
            sent[str(message_id)] = dict(entry, at=now)
            tmp = SENT.with_name(f".sent.json.{os.getpid()}.tmp")
            out = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(out, "w") as f:
                json.dump(sent, f, ensure_ascii=False)
            os.replace(tmp, SENT)
        finally:
            os.close(fd)
    except Exception:
        pass


def main():
    if sys.argv[1:2] == ["--version"]:
        print(VERSION)
        return
    try:
        event = json.load(sys.stdin)
    except Exception:
        bail()
    if not isinstance(event, dict):
        bail()
    kind = event.get("hook_event_name") or ("PreToolUse" if "tool_name" in event else "")

    # Skip configuration for child sessions and events without visible content.
    if not public_item(event) or secondary(event) or event.get("stop_hook_active") or event.get("stopHookActive"):
        bail()
    questions = []
    result_type = "decision"
    if kind == "PreToolUse":
        if event.get("tool_name") != "AskUserQuestion":
            bail()
        questions = event.get("tool_input", {}).get("questions") or []
        text = question_body(questions)
    elif kind == "Notification":
        if event.get("notification_type") not in ACTIONABLE_NOTIFICATIONS:
            bail()
        text = field(event, "message")
    elif kind == "Stop":
        if telegram_turn(event, grace=True):
            bail()                    # The module sends the reply.
        text = field(event, "last_assistant_message")
        result_type = "completed"
    else:
        bail()

    direct = text if kind == "Stop" else ""
    final, transcript_id, from_background = transcript_turn(event, direct)
    if from_background:
        bail()
    if kind != "PreToolUse":
        text = AUTOMATIC_INPUT.sub("", text or final).strip()
    if not text:
        bail()
    identity = (field(event, "prompt_id", "promptId", "turn_id", "turnId")
                or field(event, "message_id", "messageId", "uuid") or transcript_id)

    try:
        cfg = common.read_config()
    except common.ConfigError:
        bail()
    token = cfg["bot_token"].strip()
    chat_id = str(cfg["chat_id"]).strip()

    # Live sessions with notifications enabled can mirror regardless of away mode.
    info = registration(event)
    if kind == "PreToolUse" or not info or not notify_on():
        mode = FORCED if telegram_turn(event) else away_state(cfg)
        if not mode:
            bail()                      # Keep the interaction in the terminal.

    project = os.path.basename(str(event.get("cwd") or "").rstrip("/"))
    name = safe_title(one_line(info, "project") or project)
    title = safe_title(info.get("title"))
    header = name
    if name == DEFAULT_TITLE or title.startswith(f"{name} · "):
        header = title
    elif title not in {DEFAULT_TITLE, name}:
        combined = safe_title(f"{name} · {title}")
        if combined != DEFAULT_TITLE:
            header = combined

    body = "" if kind == "PreToolUse" else format_notification(header, result_type, text, provider="Claude")
    claim = claim_event(event, kind, identity, text)
    if claim is None:
        bail()
    if kind == "PreToolUse":
        auto = mode == AUTO           # Only automatic mode tracks inactivity.
        bot = Bot(token, chat_id, AUTO_POLL_CHUNK if auto else POLL_CHUNK)
        answer_questions(bot, questions, header, cfg.get("wait_timeout_sec", 3600),
                         came_back if auto else never, claim)
        return

    mirror_detached(Bot(token, chat_id), body, event, project, claim)


try:
    main()
except SystemExit:
    raise
except Exception:
    bail()
