#!/usr/bin/env python3
"""Claude Code to Telegram hook for when the user is away from the computer.

One file handles three events, distinguished by hook_event_name.
  * PreToolUse / AskUserQuestion sends a question with Telegram buttons and
    returns the answer to Claude Code.
  * Stop mirrors Claude's final message for the turn to Telegram.
  * Notification mirrors Claude Code notifications to Telegram.

The user is away in either of two cases.
  * forced: the user enabled away mode with ccask_away.py on and it has not expired.
  * auto: keyboard and mouse have been idle for auto_away_idle_min minutes
    (default 30). Zero disables auto mode. macOS idle time comes from ioreg.
Otherwise the hook exits silently and the terminal handles the event.

In auto mode the hook monitors idle time while waiting and returns the question
to the terminal if the user comes back. Forced mode does not monitor idle time.

The hook also yields to the terminal if the config is missing or incomplete,
the bot queue times out, Telegram is unavailable, or no answer arrives in time.

Any error exits silently with status 0 so the hook cannot break the session.
"""

import fcntl
import json
import os
import pathlib
import re
import subprocess
import sys
import time
import urllib.request

CONFIG = pathlib.Path(os.environ.get(
    "CCASK_CONFIG",
    pathlib.Path.home() / ".config" / "ccask" / "config.json",
))
LOCK = pathlib.Path.home() / ".claude" / "hooks" / ".ccask.lock"
AWAY = pathlib.Path.home() / ".claude" / "hooks" / ".ccask-away"
API = "https://telegram.invalid/bot{token}/{method}"  # Offline compatibility fixture.
IOREG = "/usr/sbin/ioreg"
POLL_CHUNK = 25          # Seconds per Telegram long poll
AUTO_POLL_CHUNK = 10     # Same in auto mode to detect the user's return quickly
BUTTON_LIMIT = 40        # Maximum characters in a button label
AUTO_IDLE_MIN = 30       # Default idle minutes (auto_away_idle_min)
RETURN_IDLE_SEC = 60     # A shorter idle time means the user returned
MIRROR_TIMEOUT = 10      # Seconds to send the mirrored message
TG_LIMIT = 4096          # Telegram message limit in UTF-16 units
ELLIPSIS = "…"           # Appended to truncated messages
TRANSCRIPT_TAIL = 200 * 1024   # Bytes to read from the end of the transcript

FORCED = "forced"
AUTO = "auto"


def bail():
    """Return the question to the terminal."""
    sys.exit(0)


class Returned(Exception):
    """The user returned to the computer while the hook waited."""


def idle_seconds():
    """Seconds since keyboard or mouse activity on macOS, or None if unavailable."""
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
    """Idle threshold for auto mode in seconds. Zero disables auto mode."""
    try:
        minutes = float(cfg.get("auto_away_idle_min", AUTO_IDLE_MIN))
    except Exception:
        minutes = AUTO_IDLE_MIN
    return minutes * 60 if minutes > 0 else 0


def forced_away():
    """Return True if the user marked themselves away and the period has not expired."""
    try:
        until = float(AWAY.read_text().strip())
    except Exception:
        return False
    if until < time.time():
        AWAY.unlink(missing_ok=True)
        return False
    return True


def away_state(cfg):
    """FORCED, AUTO, or None (at the computer)."""
    if forced_away():
        return FORCED
    threshold = auto_threshold_sec(cfg)
    if threshold:
        idle = idle_seconds()
        if idle is not None and idle >= threshold:
            return AUTO
    return None


def came_back():
    """Return True if the keyboard or mouse was recently used."""
    idle = idle_seconds()
    return idle is not None and idle < RETURN_IDLE_SEC


def never():
    return False


def wait_for_lock(fd, deadline, should_abort=never):
    """Wait for the bot: only one hook may use it at a time."""
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            if time.time() >= deadline or should_abort():
                return False
            time.sleep(2)


def clip(text, limit=TG_LIMIT):
    """Trim to the Telegram limit, retaining the beginning and appending “…”."""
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
        return self.call("sendMessage", payload, timeout)["result"]["message_id"]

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
        """Drain updates accumulated before startup to avoid handling an old tap."""
        try:
            res = self.call("getUpdates", {"offset": -1, "timeout": 0}, 20)["result"]
            if res:
                self.offset = res[-1]["update_id"] + 1
        except Exception:
            pass

    def poll(self, deadline, should_abort=never):
        """Yield updates from our chat until the deadline.

        Before each poll, call should_abort() and raise Returned if it is true.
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
                chat = (
                    upd.get("callback_query", {}).get("message", {}).get("chat")
                    or upd.get("message", {}).get("chat")
                    or {}
                )
                if str(chat.get("id")) != str(self.chat_id):
                    continue          # Silently ignore another chat
                yield upd


def render(question, chosen, project):
    """Message text containing the question and options."""
    lines = [f"📁 {project}", ""] if project else []
    if question.get("header"):
        lines.append(f"❓ {question['header']}")
        lines.append("")
    lines.append(question["question"])
    lines.append("")
    for i, opt in enumerate(question["options"]):
        lines.append(f"{'☑' if i in chosen else '·'} {opt['label']}")
        if opt.get("description"):
            lines.append(f"   {opt['description']}")
    lines.append("")
    if question.get("multiSelect"):
        lines.append('Select multiple options and tap Done.')
    lines.append('✍️ Or reply to this message with your own answer.')
    return "\n".join(lines)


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
        rows.append([{"text": '✅ Done', "callback_data": f"{nonce}:done"}])
    return rows


def ask(bot, question, deadline, project, should_abort=never):
    """Ask one question and return the answer string, or None on timeout."""
    nonce = os.urandom(4).hex()
    chosen = set()
    options = question["options"]
    msg_id = bot.send(render(question, chosen, project), keyboard_for(question, nonce, chosen))

    def finish(text):
        bot.edit(msg_id, f"{question['question']}\n\n➡️ {text}")
        return text

    try:
        for upd in bot.poll(deadline, should_abort):
            if "message" in upd:
                text = (upd["message"].get("text") or "").strip()
                if text:
                    return finish(text)
                continue

            cq = upd.get("callback_query")
            if not cq:
                continue
            data = cq.get("data", "")
            bot.ack(cq["id"])
            if not data.startswith(nonce + ":"):
                continue                    # Tap on another user's or an old question
            key = data.split(":", 1)[1]

            if key == "done":
                if not chosen:
                    continue
                return finish(", ".join(options[i]["label"] for i in sorted(chosen)))

            idx = int(key)
            if not question.get("multiSelect"):
                return finish(options[idx]["label"])
            chosen.symmetric_difference_update({idx})
            bot.edit(msg_id, render(question, chosen, project), keyboard_for(question, nonce, chosen))
    except Returned:
        bot.edit(msg_id, f"{question['question']}\n\n⌨️ Question moved to the terminal.")
        return None

    bot.edit(msg_id, f"{question['question']}\n\n⌛️ Timed out. Question moved to the terminal.")
    return None


def answer_questions(bot, questions, project, wait, should_abort):
    """PreToolUse: ask questions in Telegram and return answers to Claude Code."""
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = os.open(str(LOCK), os.O_CREAT | os.O_RDWR, 0o600)
    if not wait_for_lock(lock_fd, time.time() + wait, should_abort):
        bail()                          # Never reached the front of the queue (or the user returned)

    # The timeout starts when the hook reaches the front of the queue
    deadline = time.time() + wait

    bot.drain()

    answers = {}
    for question in questions:
        answer = ask(bot, question, deadline, project, should_abort)
        if answer is None:
            bail()                      # Timed out, so move the entire question to the terminal
        answers[question["question"]] = answer

    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
            "updatedInput": {"answers": answers},
        }
    }, ensure_ascii=False))


def block_text(content):
    """Extract text from message.content, which may be a string or a list of blocks."""
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts = [b.get("text", "") for b in content
             if isinstance(b, dict) and b.get("type") == "text"
             and isinstance(b.get("text"), str)]
    return "\n\n".join(p.strip() for p in parts if p.strip())


def last_assistant_text(path):
    """Last Claude text in the current turn from the JSONL transcript, or an empty string if absent."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            start = max(0, size - TRANSCRIPT_TAIL)
            f.seek(start)
            lines = f.read().decode("utf-8", errors="replace").splitlines()
    except Exception:
        return ""
    if start > 0:
        lines = lines[1:]               # The first line of the tail is likely truncated
    for line in reversed(lines):
        try:
            rec = json.loads(line)
            if not isinstance(rec, dict) or rec.get("isSidechain"):
                continue                # Metadata or subagent messages
            kind = rec.get("type")
            text = block_text((rec.get("message") or {}).get("content"))
        except Exception:
            continue                    # Skip the malformed line
        if kind == "assistant" and text:
            return text
        if kind == "user" and text:
            return ""                   # Reached the user message, so this turn had no text
    return ""


def with_header(project, body):
    return f"📁 {project}\n\n{body}" if project else body


def mirror(bot, text):
    """One-way mirror: sendMessage only, with no queue or waiting."""
    bot.send(clip(text), timeout=MIRROR_TIMEOUT)


def main():
    try:
        event = json.load(sys.stdin)
    except Exception:
        bail()
    if not isinstance(event, dict):
        bail()
    kind = event.get("hook_event_name") or ("PreToolUse" if "tool_name" in event else "")

    # Cheap checks precede config loading and ioreg
    questions = []
    if kind == "PreToolUse":
        if event.get("tool_name") != "AskUserQuestion":
            bail()
        questions = event.get("tool_input", {}).get("questions") or []
        if not questions:
            bail()
    elif kind == "Notification":
        if event.get("notification_type") == "idle_prompt":
            bail()                      # Stop already sent the same message
    elif kind != "Stop":
        bail()                          # Unknown event

    try:
        cfg = json.loads(CONFIG.read_text())
    except Exception:
        bail()
    token = cfg.get("bot_token", "").strip()
    chat_id = str(cfg.get("chat_id", "")).strip()
    if not token or ":" not in token or not chat_id:
        bail()

    mode = away_state(cfg)
    if not mode:
        bail()                          # At the computer, so use the terminal

    project = os.path.basename(str(event.get("cwd") or "").rstrip("/"))

    if kind == "PreToolUse":
        auto = mode == AUTO             # Forced away mode does not monitor idle time
        bot = Bot(token, chat_id, AUTO_POLL_CHUNK if auto else POLL_CHUNK)
        answer_questions(bot, questions, project, cfg.get("wait_timeout_sec", 3600),
                         came_back if auto else never)
        return

    if kind == "Stop":
        text = event.get("last_assistant_message")
        text = text.strip() if isinstance(text, str) else ""
        if not text and event.get("transcript_path"):
            text = last_assistant_text(os.path.expanduser(str(event["transcript_path"])))
        if not text:
            bail()
        mirror(Bot(token, chat_id), with_header(project, text))
    else:
        text = event.get("message")
        text = text.strip() if isinstance(text, str) else ""
        if not text:
            bail()
        mirror(Bot(token, chat_id), with_header(project, f"🔔 {text}"))


try:
    main()
except SystemExit:
    raise
except Exception:
    bail()
