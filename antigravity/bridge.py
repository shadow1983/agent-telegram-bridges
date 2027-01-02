"""Owner-only Telegram bridge for Antigravity Desktop conversations."""

import argparse
from contextlib import closing, suppress
import errno
import json
import os
import re
import select
import signal
import sqlite3
import sys
import threading
import time
from pathlib import Path

if os.name == "nt":
    import winbridge as fcntl
else:
    import fcntl

from antigravity_client import MAX_TRANSCRIPT_LINE_BYTES, AntigravityClient, AntigravityError
from store import DEFAULT_STATE, Store, ensure_private_dir, verify_private_fd
from telegram_content import (
    DEFAULT_TITLE, REPLY_LIMIT, format_multipart_reply, format_notification, format_reply, safe_title,
)
from telegram_transport import BOT_USERNAME, OWNER_ID, Telegram, TelegramConflict, TelegramError, read_token, require_configuration
from telegram_files import FileError, attachment_text, has_attachment, send_file, upload_lock

PAGE_SIZE = 8
CONVERSATION_CACHE_TTL_SECONDS = 45.0
TRANSCRIPT_CONFIRM_TIMEOUT_SECONDS = 30.0
PROACTIVE_POLL_INTERVAL_IDLE_SECONDS = 5.0
PROACTIVE_POLL_INTERVAL_ACTIVE_SECONDS = 2.0
PROACTIVE_IDLE_SETTLE_SECONDS = 3.0
LOCK_RETRY_TIMEOUT_SECONDS = 15.0
LOCK_RETRY_INTERVAL_SECONDS = 0.5
MAX_CONSECUTIVE_LS_ERRORS = 6
IDLE_GETUPDATES_TIMEOUT_SECONDS = 5
ACTIVE_GETUPDATES_TIMEOUT_SECONDS = 1
FORWARD_FIELDS = frozenset(
    {
        "forward_origin",
        "forward_date",
        "forward_from",
        "forward_from_chat",
        "forward_sender_name",
        "forward_from_message_id",
        "forward_signature",
        "is_automatic_forward",
        "via_bot",
        "sender_chat",
    }
)
HELP_TEXT = (
    "Antigravity bridge commands\n"
    "/chats — Choose an active chat\n"
    "/projects — Browse projects and create a chat\n"
    "/chat — Show the selected chat and its state\n"
    "/status — Show the status of recent requests\n"
    "/notify [on|off] — Manage notifications for completed tasks and questions\n"
    "/help — Show this help\n\n"
    "Text and file attachments go to the selected chat. "
    "Replies to bot messages go to the chat that each message came from."
)
BOT_COMMANDS = [
    {"command": "chats", "description": "Choose an Antigravity chat"},
    {"command": "projects", "description": "Browse projects and create a chat"},
    {"command": "chat", "description": "Current chat"},
    {"command": "status", "description": "Request status"},
    {"command": "notify", "description": "Task notifications"},
    {"command": "help", "description": "Help"},
]
STATUS_LABELS = {
    "new": "queued",
    "claimed": "sending",
    "delivered": "awaiting reply",
    "answered": "reply sent",
    "failed": "delivery failed",
}


def owner_private(sender, chat):
    """Return True only for a private chat message/callback from the human owner."""
    return (
        OWNER_ID > 0
        and isinstance(sender, dict)
        and isinstance(chat, dict)
        and type(sender.get("id")) is int
        and sender["id"] == OWNER_ID
        and sender.get("is_bot") is False
        and type(chat.get("id")) is int
        and chat["id"] == OWNER_ID
        and chat.get("type") == "private"
    )


def verified_bot_id(telegram):
    me = telegram.request("getMe")
    if (not isinstance(me, dict) or not isinstance(me.get("username"), str)
            or me["username"].lower() != BOT_USERNAME.lower() or type(me.get("id")) is not int):
        raise FileError("Unexpected Telegram bot identity")
    return me["id"]


def split_chunks(text):
    """Split a Telegram reply on code-point boundaries within its UTF-16 budget."""
    start = 0
    while start < len(text):
        units = 0
        for end in range(start, len(text)):
            units += 2 if ord(text[end]) > 0xFFFF else 1
            if units > REPLY_LIMIT:
                break
        else:
            end = len(text)
        if end < len(text):
            newline = text.rfind("\n", start + (end - start) // 2, end)
            if newline >= 0:
                end = newline + 1
        chunk = text[start:end]
        if chunk.strip():
            yield chunk
        start = end


def _parse_page(value):
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 6:
        return int(value)
    return None


def _parse_evidence(raw):
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    return {}


def acquire_lock_with_retry(
    lock_file,
    timeout=LOCK_RETRY_TIMEOUT_SECONDS,
    interval=LOCK_RETRY_INTERVAL_SECONDS,
    should_stop=None,
    monotonic_fn=time.monotonic,
    sleep_fn=time.sleep,
    flock_fn=fcntl.flock,
):
    """Attempt non-blocking exclusive flock with bounded retries."""
    deadline = monotonic_fn() + timeout
    while True:
        if should_stop is not None and should_stop():
            return False
        try:
            flock_fn(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if monotonic_fn() >= deadline:
                return False
            remaining = max(0.0, deadline - monotonic_fn())
            sleep_fn(min(interval, remaining))


class ParentDeathWatcher:
    """Stop the bridge when its supervising process exits."""

    def __init__(self, on_parent_exit, ppid_fn=os.getppid, poll_interval=1.0):
        self._on_parent_exit = on_parent_exit
        self._ppid_fn = ppid_fn
        self._poll_interval = max(0.01, float(poll_interval))
        self._initial_ppid = self._ppid_fn()
        self._parent_start = None
        self._stop_event = threading.Event()
        self._thread = None
        self._fired = False
        self._lock = threading.Lock()

    def _fire_exit(self):
        with self._lock:
            if self._fired or self._stop_event.is_set():
                return
            self._fired = True
        try:
            print("Parent process exited; shutting down bridge cleanly", file=sys.stderr)
        except OSError:
            pass
        self._on_parent_exit()

    def _poll_fallback(self):
        while not self._stop_event.is_set():
            if self._ppid_fn() != self._initial_ppid:
                self._fire_exit()
                return
            self._stop_event.wait(self._poll_interval)

    def _run(self):
        if os.name == "nt":
            # Windows retains the original getppid() even after exit and may reuse that PID.
            while not self._stop_event.is_set():
                if fcntl.process_start(self._initial_ppid) != self._parent_start:
                    self._fire_exit()
                    return
                self._stop_event.wait(self._poll_interval)
            return
        kq = None
        try:
            kq = select.kqueue()
            ev = select.kevent(
                self._initial_ppid,
                filter=select.KQ_FILTER_PROC,
                flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                fflags=select.KQ_NOTE_EXIT,
            )
            kq.control([ev], 0, 0)
        except (OSError, AttributeError):
            if kq is not None:
                try:
                    kq.close()
                except OSError:
                    pass
            self._poll_fallback()
            return

        try:
            while not self._stop_event.is_set():
                if self._ppid_fn() != self._initial_ppid:
                    self._fire_exit()
                    return
                try:
                    events = kq.control(None, 1, self._poll_interval)
                except OSError as err:
                    if self._stop_event.is_set():
                        return
                    if err.errno == errno.EINTR:
                        continue
                    break
                if events:
                    self._fire_exit()
                    return
        finally:
            try:
                kq.close()
            except OSError:
                pass

        if not self._stop_event.is_set():
            self._poll_fallback()

    def start(self):
        if self._thread is not None:
            return
        self._stop_event.clear()
        if os.name == "nt":
            self._parent_start = fcntl.process_start(self._initial_ppid) if self._initial_ppid > 1 else None
            if self._parent_start is None:
                self._fire_exit()
                return
        elif self._initial_ppid <= 1:
            return
        self._thread = threading.Thread(
            target=self._run,
            name="parent-death-watcher",
            daemon=True,
        )
        self._thread.start()

    def stop(self):
        """Stop and join the watcher thread."""
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=max(2.0, self._poll_interval + 1.0))
            self._thread = None


class Bridge:
    """Coordinates Telegram ingress/egress with Antigravity Desktop and SQLite state."""

    def __init__(self, telegram, store, client, bot_id):
        self.telegram = telegram
        self.store = store
        self.client = client
        self.bot_id = bot_id
        self._idle_since = {}
        self._conv_cache = {}
        self._last_proactive_poll = None
        self._proactive_idle_since = {}
        self._proactive_idle_signatures = {}
        self._has_running_conversations = False
        self.consecutive_ls_errors = 0
        self.should_exit_for_restart = False
        self._in_tick = False
        self._ls_error_counted_this_tick = False

    def _record_ls_success(self):
        self.consecutive_ls_errors = 0
        self.should_exit_for_restart = False
        self._ls_error_counted_this_tick = False

    def _record_ls_error(self, err):
        if getattr(err, "not_found", False):
            return
        if self._in_tick:
            if self._ls_error_counted_this_tick:
                return
            self._ls_error_counted_this_tick = True
        self.consecutive_ls_errors += 1
        if self.consecutive_ls_errors >= MAX_CONSECUTIVE_LS_ERRORS:
            self.should_exit_for_restart = True

    def _redact(self, text):
        cleaned = self.telegram.redact(text)
        csrf = getattr(self.client, "csrf_token", "")
        if isinstance(cleaned, str) and isinstance(csrf, str) and csrf:
            cleaned = cleaned.replace(csrf, "[redacted]")
        return cleaned

    def _display_name(self, raw, fallback):
        display = safe_title(raw) if self._redact(raw) == raw else DEFAULT_TITLE
        return fallback if display == DEFAULT_TITLE else display

    def _chat_label(self, conversation):
        fallback = "Antigravity project" if conversation.get("project_id") else "No project"
        project = self._display_name(conversation.get("project_name"), fallback)
        title = self._display_name(conversation.get("title"), "Antigravity chat")
        return f"{project} · {title}"

    def _notification_title(self, conversation):
        names = []
        for key in ("project_name", "title"):
            display = self._display_name(conversation.get(key), DEFAULT_TITLE)
            if display == DEFAULT_TITLE or display.casefold() in {
                "no project", "antigravity", "chat antigravity", "antigravity chat",
            }:
                continue
            if not names or display.casefold() != names[0].casefold():
                names.append(display)
        if not names:
            return DEFAULT_TITLE
        combined = safe_title(" · ".join(names))
        return combined if combined != DEFAULT_TITLE else names[0]

    def _redact_value(self, value):
        if isinstance(value, str):
            return self._redact(value)
        if isinstance(value, dict):
            return {
                (self._redact(k) if isinstance(k, str) else k): self._redact_value(v)
                for k, v in value.items()
            }
        if isinstance(value, list):
            return [self._redact_value(item) for item in value]
        return value

    def _upsert_route_if_changed(self, conv_id, project_id="", project_name="", title=""):
        existing = self.store.get_conversation_meta(conv_id)
        pid = project_id or ""
        pname = project_name or ""
        ctitle = title or ""
        if (
            existing is not None
            and (existing.get("project_id") or "") == pid
            and (existing.get("project_name") or "") == pname
            and (existing.get("title") or "") == ctitle
        ):
            return
        self.store.upsert_route(conv_id, pid, pname, ctitle)

    def _upsert_proactive_if_changed(
        self,
        conv_id,
        current_state,
        *,
        last_run_state,
        last_user_step,
        last_notified_user_step,
        last_notified_step,
        notified_questions,
    ):
        norm_q = sorted({q for q in (notified_questions or ()) if type(q) is int})
        if (
            current_state is not None
            and current_state["last_run_state"] == (last_run_state or "")
            and current_state["last_user_step"] == int(last_user_step)
            and current_state["last_notified_user_step"] == int(last_notified_user_step)
            and current_state["last_notified_step"] == int(last_notified_step)
            and current_state["notified_questions"] == norm_q
        ):
            return
        self.store.upsert_proactive_state(
            conv_id,
            last_run_state=last_run_state,
            last_user_step=last_user_step,
            last_notified_user_step=last_notified_user_step,
            last_notified_step=last_notified_step,
            notified_questions=norm_q,
        )

    def _invalidate_conversation_cache(self):
        self._conv_cache.clear()

    def _list_conversations_cached(self, project_id=None, force_refresh=False):
        key = project_id or None
        now = time.monotonic()
        if force_refresh:
            self._conv_cache.clear()
        else:
            cached = self._conv_cache.get(key)
            if cached is not None:
                cached_at, items = cached
                if (now - cached_at) < CONVERSATION_CACHE_TTL_SECONDS:
                    return [dict(item) for item in items]
        try:
            items = self.client.list_conversations(project_id=project_id)
        except AntigravityError as err:
            self._record_ls_error(err)
            raise
        self._record_ls_success()
        self._conv_cache[key] = (time.monotonic(), [dict(item) for item in items])
        return items

    def _run_state_label(self, run_state):
        if run_state == "RUN_STATE_IDLE":
            return "idle"
        if run_state:
            return "busy"
        return "unavailable"

    def _paginate(self, items, page):
        total = len(items)
        if total == 0:
            return [], 0, 0
        max_page = (total - 1) // PAGE_SIZE
        clamped = min(max(page, 0), max_page)
        start = clamped * PAGE_SIZE
        return items[start : start + PAGE_SIZE], clamped, total

    def _show_chats(self, page=0, force_refresh=False):
        try:
            conversations = self._list_conversations_cached(force_refresh=force_refresh)
        except AntigravityError:
            self.store.enqueue_outbox(
                OWNER_ID,
                "⚠️ Antigravity Desktop is unavailable. Try /chats again later.",
            )
            return

        if not conversations:
            self.store.enqueue_outbox(
                OWNER_ID,
                "There are no active Antigravity chats.",
                markup={"inline_keyboard": [[{"text": "📁 Browse projects", "callback_data": "projlist:0"}]]},
            )
            return

        with self.store.transaction():
            routes = [
                (
                    conv,
                    self.store.upsert_route(
                        conv["conversation_id"],
                        conv["project_id"],
                        conv["project_name"],
                        conv["title"],
                    ),
                )
                for conv in conversations
            ]

        slice_items, clamped, total = self._paginate(routes, page)
        buttons = []
        for conv, route in slice_items:
            prefix = "⏳ " if conv.get("run_state") == "RUN_STATE_RUNNING" else ""
            label = f"{prefix}{self._chat_label(conv)}"[:60]
            buttons.append([{"text": label, "callback_data": f"c:{route}"}])

        nav = []
        if clamped > 0:
            nav.append({"text": "←", "callback_data": f"p:{clamped - 1}"})
        if (clamped + 1) * PAGE_SIZE < total:
            nav.append({"text": "→", "callback_data": f"p:{clamped + 1}"})
        if nav:
            buttons.append(nav)
        buttons.append([{"text": "📁 Browse projects", "callback_data": "projlist:0"}])

        self.store.enqueue_outbox(
            OWNER_ID,
            "Choose an Antigravity chat",
            markup={"inline_keyboard": buttons},
        )

    def _show_projects(self, page=0):
        try:
            projects = self.client.list_projects()
            if not projects:
                self.store.enqueue_outbox(
                    OWNER_ID,
                    "No Antigravity projects were found.",
                    markup={"inline_keyboard": [[{"text": "⬅️ All chats", "callback_data": "p:0"}]]},
                )
                return

            with self.store.transaction():
                routes = [
                    (proj, self.store.upsert_project_route(proj["id"], proj["name"]))
                    for proj in projects
                ]
        except Exception as err:
            print(f"Failed to list projects: {self._redact(str(err))}", file=sys.stderr)
            self.store.enqueue_outbox(
                OWNER_ID,
                "⚠️ Could not load Antigravity projects. Try /projects again later.",
            )
            return

        slice_items, clamped, total = self._paginate(routes, page)
        buttons = []
        for proj, proj_route in slice_items:
            name = self._display_name(proj["name"], "Antigravity project")
            label = f"📁 {name}"[:60]
            buttons.append([{"text": label, "callback_data": f"proj:{proj_route}:0"}])

        nav = []
        if clamped > 0:
            nav.append({"text": "←", "callback_data": f"projlist:{clamped - 1}"})
        if (clamped + 1) * PAGE_SIZE < total:
            nav.append({"text": "→", "callback_data": f"projlist:{clamped + 1}"})
        if nav:
            buttons.append(nav)
        buttons.append([{"text": "⬅️ All chats", "callback_data": "p:0"}])

        self.store.enqueue_outbox(
            OWNER_ID,
            "Choose an Antigravity project",
            markup={"inline_keyboard": buttons},
        )

    def _show_project_chats(self, project_route, page=0, force_refresh=False):
        proj = self.store.get_project_by_route(project_route)
        if proj is None:
            self.store.enqueue_outbox(OWNER_ID, "This project is unavailable. Try /projects.")
            return

        try:
            conversations = self._list_conversations_cached(
                project_id=proj["project_id"],
                force_refresh=force_refresh,
            )
        except AntigravityError:
            self.store.enqueue_outbox(
                OWNER_ID,
                "⚠️ Antigravity Desktop is unavailable. Try /projects again later.",
            )
            return

        with self.store.transaction():
            routes = [
                (
                    conv,
                    self.store.upsert_route(
                        conv["conversation_id"],
                        conv["project_id"],
                        conv["project_name"],
                        conv["title"],
                    ),
                )
                for conv in conversations
            ]

        slice_items, clamped, total = self._paginate(routes, page)
        buttons = []
        for conv, route in slice_items:
            prefix = "⏳ " if conv.get("run_state") == "RUN_STATE_RUNNING" else ""
            title = self._display_name(conv["title"], "Antigravity chat")
            label = f"{prefix}{title}"[:60]
            buttons.append([{"text": label, "callback_data": f"c:{route}"}])

        nav = []
        if clamped > 0:
            nav.append({"text": "←", "callback_data": f"pchat:{project_route}:{clamped - 1}"})
        if (clamped + 1) * PAGE_SIZE < total:
            nav.append({"text": "→", "callback_data": f"pchat:{project_route}:{clamped + 1}"})
        if nav:
            buttons.append(nav)
        buttons.append(
            [
                {"text": "➕ New chat", "callback_data": f"newchat:{project_route}"},
                {"text": "⬅️ All chats", "callback_data": "p:0"},
            ]
        )

        name = self._display_name(proj["name"], "Antigravity project")
        header = (f"Choose a chat in the project “{name}”." if slice_items
                  else f"There are no active chats in the project “{name}”.")
        self.store.enqueue_outbox(OWNER_ID, header, markup={"inline_keyboard": buttons})

    def _create_new_chat(self, project_route):
        proj = self.store.get_project_by_route(project_route)
        if proj is None:
            self.store.enqueue_outbox(OWNER_ID, "This project is unavailable. Try /projects.")
            return
        try:
            conv = self.client.create_conversation(proj["project_id"])
        except AntigravityError as err:
            self._record_ls_error(err)
            name = self._display_name(proj["name"], "Antigravity project")
            self.store.enqueue_outbox(
                OWNER_ID,
                f"⚠️ Could not create a chat in the project “{name}”.",
            )
            return
        self._record_ls_success()

        with self.store.transaction():
            self.store.upsert_route(
                conv["conversation_id"],
                conv["project_id"],
                conv["project_name"],
                conv["title"],
            )
            self.store.set_setting("selected_conversation_id", conv["conversation_id"])
            self.store.enqueue_outbox(
                OWNER_ID,
                f"✅ Created and selected {self._chat_label(conv)}",
                conversation_id=conv["conversation_id"],
            )
        self._invalidate_conversation_cache()

    def _select_chat(self, route):
        meta = self.store.get_conversation_by_route(route)
        if meta is None:
            self.store.enqueue_outbox(OWNER_ID, "This chat is unavailable. Try /chats.")
            return

        conv_id = meta["conversation_id"]
        try:
            conv = self.client.get_conversation(conv_id)
        except AntigravityError as err:
            self._record_ls_error(err)
            if err.not_found:
                self.store.enqueue_outbox(OWNER_ID, "This chat could no longer be found. Try /chats.")
                return
            self.store.set_setting("selected_conversation_id", conv_id)
            label = self._chat_label(meta)
            self.store.enqueue_outbox(
                OWNER_ID,
                f"✅ Selected {label} (state temporarily unavailable)",
                conversation_id=conv_id,
            )
            return
        self._record_ls_success()

        with self.store.transaction():
            self.store.upsert_route(
                conv["conversation_id"],
                conv["project_id"],
                conv["project_name"],
                conv["title"],
            )
            self.store.set_setting("selected_conversation_id", conv["conversation_id"])
            state_label = self._run_state_label(conv.get("run_state", ""))
            self.store.enqueue_outbox(
                OWNER_ID,
                f"✅ Selected {self._chat_label(conv)} ({state_label})",
                conversation_id=conv["conversation_id"],
            )

    def _show_current_chat(self):
        conv_id = self.store.setting("selected_conversation_id")
        if not conv_id:
            self.store.enqueue_outbox(
                OWNER_ID,
                "No chat is selected. Use /chats or /projects to choose one.",
            )
            return

        meta = self.store.get_conversation_meta(conv_id) or {}
        try:
            conv = self.client.get_conversation(conv_id)
        except AntigravityError as err:
            self._record_ls_error(err)
            self.store.enqueue_outbox(
                OWNER_ID,
                f"Current chat · {self._chat_label(meta)}\nState · unavailable",
                conversation_id=conv_id,
            )
            return
        self._record_ls_success()

        self.store.upsert_route(
            conv["conversation_id"],
            conv["project_id"],
            conv["project_name"],
            conv["title"],
        )
        state_label = self._run_state_label(conv.get("run_state", ""))
        self.store.enqueue_outbox(
            OWNER_ID,
            f"Current chat · {self._chat_label(conv)}\nState · {state_label}",
            conversation_id=conv_id,
        )

    def _show_status(self):
        rows = self.store.recent_status(OWNER_ID, limit=8)
        if not rows:
            self.store.enqueue_outbox(OWNER_ID, "The request queue is empty.")
            return
        lines = []
        for row in rows:
            label = STATUS_LABELS.get(row["state"], row["state"])
            meta = self.store.get_conversation_meta(row["conversation_id"])
            if meta and meta.get("title"):
                title = self._display_name(meta["title"], "Antigravity chat")
                lines.append(f"#{row['id']} — {label} ({title[:40]})")
            else:
                lines.append(f"#{row['id']} — {label}")
        self.store.enqueue_outbox(OWNER_ID, "\n".join(lines))

    def _handle_callback_data(self, data):
        if not isinstance(data, str) or not data:
            return
        kind, _, rest = data.partition(":")
        if kind == "c" and rest:
            self._select_chat(rest)
        elif kind == "p":
            page = _parse_page(rest)
            if page is not None:
                self._show_chats(page)
        elif kind == "projlist":
            page = _parse_page(rest)
            if page is not None:
                self._show_projects(page)
        elif kind in ("proj", "pchat"):
            proj_route, sep, page_str = rest.partition(":")
            page = _parse_page(page_str)
            if proj_route and sep and page is not None:
                self._show_project_chats(proj_route, page)
        elif kind == "newchat" and rest:
            self._create_new_chat(rest)

    def _extract_valid_callback(self, update):
        callback = update.get("callback_query")
        if not isinstance(callback, dict):
            return None, None
        cb_msg = callback.get("message")
        if not isinstance(cb_msg, dict):
            return None, None
        cb_from = cb_msg.get("from")
        if (
            owner_private(callback.get("from"), cb_msg.get("chat"))
            and isinstance(cb_from, dict)
            and cb_from.get("id") == self.bot_id
        ):
            return callback.get("id"), callback.get("data")
        return None, None

    def _valid_message(self, message):
        return (
            isinstance(message, dict)
            and owner_private(message.get("from"), message.get("chat"))
            and type(message.get("message_id")) is int
            and not FORWARD_FIELDS.intersection(message)
            and message.get("external_reply") is None
            and message.get("reply_to_story") is None
        )

    def _ingest_message_in_tx(self, message):
        """Validate a message and enqueue non-command prompts inside the active transaction."""
        if not self._valid_message(message):
            return None
        body = message.get("text")
        if not isinstance(body, str) or not body.strip():
            return None

        stripped = body.strip()
        if stripped.startswith("/"):
            parts = stripped.split(maxsplit=1)
            raw_cmd = parts[0]
            arg = parts[1].strip() if len(parts) > 1 else ""
            if "@" in raw_cmd:
                command, _, bot = raw_cmd.partition("@")
                if bot.lower() != BOT_USERNAME.lower():
                    return None
            else:
                command = raw_cmd
            return (command.lower(), arg)

        target_conv_id, error = self._message_target(message)
        if error:
            self.store.enqueue_outbox(OWNER_ID, error)
        if target_conv_id:
            self.store.enqueue_inbox(OWNER_ID, OWNER_ID, message["message_id"], target_conv_id, body)
        return None

    def _message_target(self, message):
        if message.get("reply_to_message") is not None:
            reply_id = self._bot_reply_id(message)
            if reply_id is None:
                return None, None
            target_conv_id = self.store.conversation_for_bot_message(OWNER_ID, reply_id)
            if not target_conv_id:
                return None, "The original chat for this message was not found. Use /chats or /projects to choose a chat."
        else:
            target_conv_id = self.store.setting("selected_conversation_id")
            if not target_conv_id:
                return None, "Use /chats or /projects to choose a chat."
        return target_conv_id, None

    def _bot_reply_id(self, message):
        reply = message.get("reply_to_message")
        if isinstance(reply, dict) and type(reply.get("message_id")) is int:
            sender = reply.get("from")
            if isinstance(sender, dict) and sender.get("id") == self.bot_id:
                return reply["message_id"]
        return None

    def _wait_for_upload_receipt(self, update_id, message, is_attachment):
        if self._bot_reply_id(message) is None or not self._valid_message(message):
            return
        text = message.get("text")
        if not is_attachment and (not isinstance(text, str) or not text.strip() or text.strip().startswith("/")):
            return
        if update_id < int(self.store.setting("offset", 0) or 0):
            return
        try:
            # A local upload may be visible in Telegram before its reply route is committed.
            with upload_lock(self.store.state_dir):
                pass
        except FileError as error:
            raise TelegramError(str(error)) from None

    def _prepare_attachment(self, update_id, message):
        if update_id < int(self.store.setting("offset", 0) or 0) or not self._valid_message(message):
            return None, None, None
        duplicate = self.store.db.execute("""
            SELECT 1 FROM inbox WHERE chat_id=? AND telegram_message_id=?
        """, (OWNER_ID, message["message_id"])).fetchone()
        if duplicate:
            return None, None, None
        conv_id, error = self._message_target(message)
        if not conv_id:
            return None, None, error
        if self.store.get_conversation_meta(conv_id) is None:
            return None, None, "The attachment's chat is unavailable. Use /chats or /projects to choose a chat."
        try:
            path = self.telegram.receive_file(message, self.store.state_dir / "downloads")
        except FileError as error:
            return None, None, f"Could not receive the attachment. {error}"
        return conv_id, path, None

    def _handle_notify(self, arg):
        value = arg.strip().lower() if isinstance(arg, str) else ""
        if not value:
            enabled = self.store.setting("proactive_enabled", "1") == "1"
            status = "on" if enabled else "off"
            self.store.enqueue_outbox(OWNER_ID, f"Task notifications are {status}.")
        elif value == "on":
            self.store.set_setting("proactive_enabled", "1")
            self._last_proactive_poll = None
            self.store.enqueue_outbox(OWNER_ID, "Task notifications are on.")
        elif value == "off":
            self.store.set_setting("proactive_enabled", "0")
            self._has_running_conversations = False
            self._proactive_idle_since.clear()
            self._proactive_idle_signatures.clear()
            self.store.enqueue_outbox(OWNER_ID, "Task notifications are off.")
        else:
            self.store.enqueue_outbox(
                OWNER_ID,
                "Use /notify, /notify on, or /notify off.",
            )

    def _handle_command(self, cmd, arg):
        if cmd == "/chats":
            self._show_chats(0, force_refresh=True)
        elif cmd == "/projects":
            self._invalidate_conversation_cache()
            self._show_projects(0)
        elif cmd == "/chat" and arg:
            self._select_chat(arg)
        elif cmd == "/chat":
            self._show_current_chat()
        elif cmd == "/status":
            self._show_status()
        elif cmd == "/notify":
            self._handle_notify(arg)
        elif cmd in ("/help", "/start"):
            self.store.enqueue_outbox(OWNER_ID, HELP_TEXT)
        else:
            self.store.enqueue_outbox(OWNER_ID, HELP_TEXT)

    def apply(self, update, *, answer_callback=True):
        """Process a single Telegram update atomically with offset advancement."""
        if not isinstance(update, dict):
            raise ValueError("Telegram update must be a dict")
        update_id = update.get("update_id")
        if type(update_id) is not int:
            raise ValueError("Telegram update has no integer update_id")

        acknowledgment = None
        callback_data = None
        command_action = None
        has_callback = isinstance(update.get("callback_query"), dict)
        message = update.get("message")
        is_attachment = not has_callback and isinstance(message, dict) and has_attachment(message)
        if not has_callback and isinstance(message, dict):
            self._wait_for_upload_receipt(update_id, message, is_attachment)
        conv_id, path, error = self._prepare_attachment(update_id, message) if is_attachment else (None, None, None)
        retained = False
        try:
            with self.store.transaction():
                current_offset = int(self.store.setting("offset", 0) or 0)
                if update_id < current_offset:
                    return
                if has_callback:
                    acknowledgment, callback_data = self._extract_valid_callback(update)
                elif is_attachment:
                    if path is not None:
                        if self.store.get_conversation_meta(conv_id) is None:
                            error = "The attachment's chat is unavailable. Use /chats or /projects to choose a chat."
                        else:
                            body = attachment_text(path, message.get("caption"))
                            if re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,199}", conv_id):
                                body = f"For an explicitly requested file reply, use `--conversation-id {conv_id}`.\n{body}"
                            retained = self.store.enqueue_inbox(
                                OWNER_ID, OWNER_ID, message["message_id"], conv_id, body,
                            ) is not None
                    if error:
                        self.store.enqueue_outbox(OWNER_ID, error)
                elif "message" in update:
                    command_action = self._ingest_message_in_tx(message)

                self.store.set_setting("offset", update_id + 1)
                self.store.set_setting("last_update", int(time.time()))
            if retained:
                path = None
        finally:
            if path is not None:
                with suppress(OSError):
                    path.unlink(missing_ok=True)
                    path.parent.rmdir()

        if answer_callback and acknowledgment:
            try:
                self.telegram.request("answerCallbackQuery", callback_query_id=acknowledgment)
            except TelegramError:
                pass

        if callback_data is not None:
            self._handle_callback_data(callback_data)
        elif command_action is not None:
            self._handle_command(*command_action)

    def process_deliveries(self):
        """Dispatch the next pending inbox prompt if its destination conversation is idle."""
        row = self.store.next_pending()
        if row is None:
            return False
        conv_id = row["conversation_id"]
        try:
            conv = self.client.get_conversation(conv_id)
        except AntigravityError as err:
            self._record_ls_error(err)
            if err.not_found:
                self.store.mark_failed(row["id"], {"error": "conversation_not_found"})
                self.store.enqueue_outbox(
                    row["chat_id"],
                    f"⚠️ Could not send request #{row['id']}. The chat was not found in Antigravity.",
                    conversation_id=conv_id,
                    inbox_id=row["id"],
                )
            else:
                print(
                    f"Transient GetConversation error for inbox {row['id']}: {self._redact(str(err))}",
                    file=sys.stderr,
                )
            return False
        self._record_ls_success()

        self.store.upsert_route(
            conv["conversation_id"],
            conv["project_id"],
            conv["project_name"],
            conv["title"],
        )

        if conv.get("run_state") != "RUN_STATE_IDLE":
            return False

        baseline = self.client.last_step_index(conv_id)
        if not self.store.mark_claimed(row["id"], baseline):
            return False
        try:
            receipt = self.client.send_message_as_user(conv_id, row["text"])
        except AntigravityError as err:
            if err.uncertain:
                self.store.update_evidence(row["id"], {"uncertain_send": "delivery_unconfirmed"})
                return False
            self.store.mark_failed(row["id"], {"error": "send_failed"})
            self.store.enqueue_outbox(
                row["chat_id"],
                f"⚠️ Could not send request #{row['id']} to Antigravity.",
                conversation_id=conv_id,
                inbox_id=row["id"],
            )
            return False

        self.store.mark_delivered(row["id"], baseline, evidence=self._redact_value(receipt))
        return True

    def poll_replies(self, now=None):
        """Inspect in-flight Antigravity deliveries and enqueue questions/final replies."""
        current_time = time.time() if now is None else now
        for row in self.store.in_flight():
            inbox_id = row["id"]
            conv_id = row["conversation_id"]
            evidence = _parse_evidence(row.get("evidence"))
            raw_notified = evidence.get("notified_questions")
            notified_q = [
                step for step in (raw_notified if isinstance(raw_notified, list) else ())
                if type(step) is int
            ]

            try:
                conv = self.client.get_conversation(conv_id)
            except AntigravityError as err:
                self._record_ls_error(err)
                if err.not_found:
                    self._idle_since.pop(inbox_id, None)
                    self.store.mark_failed(inbox_id, {"error": "conversation_not_found"})
                    self.store.enqueue_outbox(
                        row["chat_id"],
                        f"⚠️ The chat for request #{inbox_id} was not found in Antigravity.",
                        conversation_id=conv_id,
                        inbox_id=inbox_id,
                    )
                continue
            self._record_ls_success()

            self.store.upsert_route(
                conv["conversation_id"],
                conv["project_id"],
                conv["project_name"],
                conv["title"],
            )
            run_state = conv.get("run_state", "")
            if run_state == "RUN_STATE_IDLE":
                idle_since = self._idle_since.setdefault(inbox_id, current_time)
            else:
                self._idle_since.pop(inbox_id, None)
                idle_since = None

            if row["state"] == "claimed":
                matched = self.client.find_matching_user_step(
                    conv_id,
                    row["baseline_step"],
                    row["text"],
                )
                if matched is None:
                    if (
                        idle_since is not None
                        and (current_time - idle_since) >= TRANSCRIPT_CONFIRM_TIMEOUT_SECONDS
                    ):
                        self._idle_since.pop(inbox_id, None)
                        with self.store.transaction():
                            self.store.mark_failed(
                                inbox_id,
                                {"error": "uncertain_send_unconfirmed"},
                            )
                            self.store.enqueue_outbox(
                                row["chat_id"],
                                f"⚠️ The Antigravity transcript did not confirm delivery of request #{inbox_id}.",
                                conversation_id=conv_id,
                                inbox_id=inbox_id,
                            )
                    continue
                self.store.mark_delivered(
                    inbox_id,
                    evidence={"confirmed_via_transcript": True},
                )
                evidence["confirmed_via_transcript"] = True

            status, payload = self.client.extract_turn_reply(
                conv_id,
                row["baseline_step"],
                row["text"],
                run_state,
                notified_question_steps=notified_q,
                idle_since=idle_since,
                now=current_time,
            )

            if status == "question":
                q_step = payload["step_index"]
                reply = format_multipart_reply(
                    self._notification_title(conv), self._redact(payload["text"]),
                    decision=True, provider="Antigravity", input_limit=MAX_TRANSCRIPT_LINE_BYTES,
                )
                with self.store.transaction():
                    for chunk in split_chunks(reply):
                        self.store.enqueue_outbox(
                            row["chat_id"],
                            chunk,
                            conversation_id=conv_id,
                            inbox_id=inbox_id,
                        )
                    notified_q.append(q_step)
                    evidence["notified_questions"] = notified_q
                    self.store.update_evidence(inbox_id, evidence)
            elif status == "final":
                self._idle_since.pop(inbox_id, None)
                reply = format_multipart_reply(
                    self._notification_title(conv), self._redact(payload["text"]),
                    provider="Antigravity", input_limit=MAX_TRANSCRIPT_LINE_BYTES,
                )
                with self.store.transaction():
                    for chunk in split_chunks(reply):
                        self.store.enqueue_outbox(
                            row["chat_id"],
                            chunk,
                            conversation_id=conv_id,
                            inbox_id=inbox_id,
                        )
                    self.store.mark_answered(
                        inbox_id,
                        {
                            "reply_step": payload["step_index"],
                            "user_step_index": payload["user_step_index"],
                        },
                    )
            elif status == "empty":
                self._idle_since.pop(inbox_id, None)
                with self.store.transaction():
                    self.store.enqueue_outbox(
                        row["chat_id"],
                        format_reply(self._notification_title(conv),
                                     "The session finished the step without a text reply.",
                                     provider="Antigravity"),
                        conversation_id=conv_id,
                        inbox_id=inbox_id,
                    )
                    self.store.mark_answered(
                        inbox_id,
                        {"empty_turn": True, "user_step_index": payload["user_step_index"]},
                    )
            elif status == "pending" and payload is None:
                if (
                    idle_since is not None
                    and (current_time - idle_since) >= TRANSCRIPT_CONFIRM_TIMEOUT_SECONDS
                ):
                    self._idle_since.pop(inbox_id, None)
                    with self.store.transaction():
                        self.store.mark_failed(
                            inbox_id,
                            {"error": "turn_not_confirmed_in_transcript"},
                        )
                        self.store.enqueue_outbox(
                            row["chat_id"],
                            f"⚠️ The Antigravity transcript did not confirm the start of request #{inbox_id}.",
                            conversation_id=conv_id,
                            inbox_id=inbox_id,
                        )

    def poll_proactive(self, now=None):
        """Monitor top-level Antigravity chats for proactive question and completion alerts."""
        if self.store.setting("proactive_enabled", "1") != "1":
            self._has_running_conversations = False
            self._proactive_idle_since.clear()
            self._proactive_idle_signatures.clear()
            return

        current_time = time.time() if now is None else now
        interval = (
            PROACTIVE_POLL_INTERVAL_ACTIVE_SECONDS
            if (self._has_running_conversations or self._proactive_idle_since)
            else PROACTIVE_POLL_INTERVAL_IDLE_SECONDS
        )
        if self._last_proactive_poll is not None:
            elapsed = current_time - self._last_proactive_poll
            if 0 <= elapsed < interval:
                return
        self._last_proactive_poll = current_time

        try:
            conversations = self.client.list_conversations(max_items=100)
        except AntigravityError as err:
            self._record_ls_error(err)
            return
        self._record_ls_success()

        has_active = any(
            conv.get("run_state") == "RUN_STATE_RUNNING" for conv in conversations
        )
        live_ids = {conv["conversation_id"] for conv in conversations}
        for stale_id in [cid for cid in self._proactive_idle_since if cid not in live_ids]:
            self._proactive_idle_since.pop(stale_id, None)
        for stale_id in [cid for cid in self._proactive_idle_signatures if cid not in live_ids]:
            self._proactive_idle_signatures.pop(stale_id, None)

        if self.store.setting("proactive_initialized") != "1":
            with self.store.transaction():
                for conv in conversations:
                    conv_id = conv["conversation_id"]
                    run_state = conv.get("run_state", "")
                    self._upsert_route_if_changed(
                        conv_id,
                        conv.get("project_id", ""),
                        conv.get("project_name", ""),
                        conv.get("title", ""),
                    )
                    baseline = self.client.proactive_baseline(conv_id)
                    if run_state == "RUN_STATE_RUNNING":
                        last_notified_user_step = max(-1, baseline["last_user_step"] - 1)
                        last_notified_step = -1
                        self._proactive_idle_signatures.pop(conv_id, None)
                    else:
                        last_notified_user_step = baseline["last_user_step"]
                        last_notified_step = baseline["last_step_index"]
                        if run_state == "RUN_STATE_IDLE":
                            self._proactive_idle_signatures[conv_id] = (
                                conv.get("update_time", ""),
                                self.client.transcript_signature(conv_id),
                            )
                        else:
                            self._proactive_idle_signatures.pop(conv_id, None)
                    self.store.upsert_proactive_state(
                        conv_id,
                        last_run_state=run_state,
                        last_user_step=baseline["last_user_step"],
                        last_notified_user_step=last_notified_user_step,
                        last_notified_step=last_notified_step,
                        notified_questions=baseline["question_steps"],
                    )
                self.store.set_setting("proactive_initialized", "1")
            self._has_running_conversations = has_active
            return

        for conv in conversations:
            conv_id = conv["conversation_id"]
            run_state = conv.get("run_state", "")
            self._upsert_route_if_changed(
                conv_id,
                conv.get("project_id", ""),
                conv.get("project_name", ""),
                conv.get("title", ""),
            )
            state = self.store.get_proactive_state(conv_id)
            if state is None:
                baseline = self.client.proactive_baseline(conv_id)
                if run_state == "RUN_STATE_RUNNING":
                    last_notified_user_step = max(-1, baseline["last_user_step"] - 1)
                    notified_questions = [
                        q for q in baseline["question_steps"] if q < baseline["last_user_step"]
                    ]
                    last_notified_step = -1
                    self._proactive_idle_signatures.pop(conv_id, None)
                else:
                    last_notified_user_step = baseline["last_user_step"]
                    notified_questions = baseline["question_steps"]
                    last_notified_step = baseline["last_step_index"]
                    if run_state == "RUN_STATE_IDLE":
                        self._proactive_idle_signatures[conv_id] = (
                            conv.get("update_time", ""),
                            self.client.transcript_signature(conv_id),
                        )
                    else:
                        self._proactive_idle_signatures.pop(conv_id, None)
                self.store.upsert_proactive_state(
                    conv_id,
                    last_run_state=run_state,
                    last_user_step=baseline["last_user_step"],
                    last_notified_user_step=last_notified_user_step,
                    last_notified_step=last_notified_step,
                    notified_questions=notified_questions,
                )
                continue

            if run_state == "RUN_STATE_CANCELLING":
                self._proactive_idle_since.pop(conv_id, None)
                self._proactive_idle_signatures.pop(conv_id, None)
                baseline = self.client.proactive_baseline(conv_id)
                new_last_user_step = max(state["last_user_step"], baseline["last_user_step"])
                new_last_notified_user_step = max(
                    state["last_notified_user_step"],
                    baseline["last_user_step"],
                )
                self._upsert_proactive_if_changed(
                    conv_id,
                    state,
                    last_run_state=run_state,
                    last_user_step=new_last_user_step,
                    last_notified_user_step=new_last_notified_user_step,
                    last_notified_step=state["last_notified_step"],
                    notified_questions=state["notified_questions"],
                )
                continue

            idle_sig = None
            if run_state == "RUN_STATE_IDLE":
                idle_sig = (conv.get("update_time", ""), self.client.transcript_signature(conv_id))
                if (
                    state["last_run_state"] == "RUN_STATE_IDLE"
                    and conv_id not in self._proactive_idle_since
                    and self._proactive_idle_signatures.get(conv_id) == idle_sig
                ):
                    continue
            else:
                self._proactive_idle_signatures.pop(conv_id, None)

            status, payload = self.client.inspect_proactive_turn(
                conv_id,
                run_state,
                last_notified_user_step=state["last_notified_user_step"],
                notified_question_steps=state["notified_questions"],
            )

            if status == "question":
                self._proactive_idle_since.pop(conv_id, None)
                self._proactive_idle_signatures.pop(conv_id, None)
                q_step = payload["step_index"]
                user_step_idx = payload["user_step_index"]
                updated_questions = sorted({*state["notified_questions"], q_step})
                new_last_user_step = max(state["last_user_step"], user_step_idx)
                already_notified_by_inbox = self.store.has_inbox_question_notified(conv_id, q_step)
                owned_by_inbox = already_notified_by_inbox or self.store.has_inbox_owning_question(
                    conv_id, q_step
                )
                if not owned_by_inbox:
                    notification = format_notification(
                        self._notification_title(conv), "decision", self._redact(payload["text"]),
                        provider="Antigravity",
                    )
                    with self.store.transaction():
                        self.store.enqueue_outbox(OWNER_ID, notification, conversation_id=conv_id)
                        self._upsert_proactive_if_changed(
                            conv_id,
                            state,
                            last_run_state=run_state,
                            last_user_step=new_last_user_step,
                            last_notified_user_step=state["last_notified_user_step"],
                            last_notified_step=state["last_notified_step"],
                            notified_questions=updated_questions,
                        )
                else:
                    next_questions = (
                        updated_questions if already_notified_by_inbox else state["notified_questions"]
                    )
                    self._upsert_proactive_if_changed(
                        conv_id,
                        state,
                        last_run_state=run_state,
                        last_user_step=new_last_user_step,
                        last_notified_user_step=state["last_notified_user_step"],
                        last_notified_step=state["last_notified_step"],
                        notified_questions=next_questions,
                    )
            elif status == "running":
                has_active = True
                self._proactive_idle_since.pop(conv_id, None)
                self._proactive_idle_signatures.pop(conv_id, None)
                new_last_user_step = max(state["last_user_step"], payload["user_step_index"])
                self._upsert_proactive_if_changed(
                    conv_id,
                    state,
                    last_run_state="RUN_STATE_RUNNING",
                    last_user_step=new_last_user_step,
                    last_notified_user_step=state["last_notified_user_step"],
                    last_notified_step=state["last_notified_step"],
                    notified_questions=state["notified_questions"],
                )
            elif status == "final":
                user_step_idx = payload["user_step_index"]
                observed_running = state["last_run_state"] == "RUN_STATE_RUNNING"
                has_new_user_step = user_step_idx > state["last_user_step"]
                if not observed_running and not has_new_user_step:
                    self._proactive_idle_since.pop(conv_id, None)
                    self._upsert_proactive_if_changed(
                        conv_id,
                        state,
                        last_run_state=run_state,
                        last_user_step=state["last_user_step"],
                        last_notified_user_step=state["last_notified_user_step"],
                        last_notified_step=state["last_notified_step"],
                        notified_questions=state["notified_questions"],
                    )
                    if idle_sig is not None:
                        self._proactive_idle_signatures[conv_id] = idle_sig
                    continue

                new_last_user_step = max(state["last_user_step"], user_step_idx)
                if self.store.has_active_or_answered_inbox_for_user_step(conv_id, user_step_idx):
                    self._proactive_idle_since.pop(conv_id, None)
                    self._upsert_proactive_if_changed(
                        conv_id,
                        state,
                        last_run_state=run_state,
                        last_user_step=new_last_user_step,
                        last_notified_user_step=user_step_idx,
                        last_notified_step=payload["step_index"],
                        notified_questions=state["notified_questions"],
                    )
                    if idle_sig is not None:
                        self._proactive_idle_signatures[conv_id] = idle_sig
                    continue

                idle_since = self._proactive_idle_since.setdefault(conv_id, current_time)
                if (current_time - idle_since) < PROACTIVE_IDLE_SETTLE_SECONDS:
                    self._proactive_idle_signatures.pop(conv_id, None)
                    self._upsert_proactive_if_changed(
                        conv_id,
                        state,
                        last_run_state="RUN_STATE_RUNNING",
                        last_user_step=new_last_user_step,
                        last_notified_user_step=state["last_notified_user_step"],
                        last_notified_step=state["last_notified_step"],
                        notified_questions=state["notified_questions"],
                    )
                    continue

                self._proactive_idle_since.pop(conv_id, None)
                notification = format_notification(
                    self._notification_title(conv), "completed", self._redact(payload["text"]),
                    provider="Antigravity",
                )
                with self.store.transaction():
                    self.store.enqueue_outbox(OWNER_ID, notification, conversation_id=conv_id)
                    self._upsert_proactive_if_changed(
                        conv_id,
                        state,
                        last_run_state="RUN_STATE_IDLE",
                        last_user_step=new_last_user_step,
                        last_notified_user_step=user_step_idx,
                        last_notified_step=payload["step_index"],
                        notified_questions=state["notified_questions"],
                    )
                if idle_sig is not None:
                    self._proactive_idle_signatures[conv_id] = idle_sig
            else:
                self._proactive_idle_since.pop(conv_id, None)
                self._upsert_proactive_if_changed(
                    conv_id,
                    state,
                    last_run_state=run_state,
                    last_user_step=state["last_user_step"],
                    last_notified_user_step=state["last_notified_user_step"],
                    last_notified_step=state["last_notified_step"],
                    notified_questions=state["notified_questions"],
                )
                if idle_sig is not None:
                    self._proactive_idle_signatures[conv_id] = idle_sig

        self._has_running_conversations = has_active

    def flush_outbox(self):
        """Send one ready outbox item to Telegram safely."""
        row = self.store.next_outbox()
        if row is None:
            return False
        if not self.store.claim_outbox(row["id"]):
            return False

        try:
            if (
                row["chat_id"] != OWNER_ID
                or not isinstance(row["text"], str)
                or not row["text"]
                or len(row["text"]) > REPLY_LIMIT
            ):
                raise ValueError("Invalid outbox payload")
            if row["markup"] is not None:
                parsed_markup = json.loads(row["markup"])
                if not isinstance(parsed_markup, dict):
                    raise ValueError("Invalid outbox markup")
        except (ValueError, TypeError):
            self.store.mark_outbox_failed(row["id"])
            print(f"Invalid outbox row {row['id']} discarded", file=sys.stderr)
            return True

        try:
            params = {
                "chat_id": OWNER_ID,
                "text": self._redact(row["text"]),
                "link_preview_options": '{"is_disabled":true}',
            }
            if row["markup"] is not None:
                params["reply_markup"] = self._redact(row["markup"])
            result = self.telegram.request("sendMessage", **params)
            result_chat = result.get("chat") if isinstance(result, dict) else None
            if (
                not isinstance(result, dict)
                or not isinstance(result_chat, dict)
                or result_chat.get("id") != OWNER_ID
                or type(result.get("message_id")) is not int
            ):
                raise ValueError("Unverified Telegram delivery receipt")
        except (ValueError, TelegramError):
            print(f"Telegram output {row['id']} requires inspection", file=sys.stderr)
            return False

        self.store.mark_outbox_sent(row["id"], result["message_id"])
        return True

    def drain_outbox(self):
        """Flush all currently sendable outbox items."""
        while self.flush_outbox():
            pass

    def tick(self):
        """Execute one full bridge cycle: outbox -> dispatch -> replies -> proactive -> Telegram poll."""
        self._in_tick = True
        self._ls_error_counted_this_tick = False
        try:
            self.drain_outbox()
            self.process_deliveries()
            self.poll_replies()
            self.poll_proactive()
            self.drain_outbox()

            offset = int(self.store.setting("offset", 0) or 0)
            last_update = int(self.store.setting("last_update", 0) or 0)
            if offset != 0 and last_update and (time.time() - last_update) >= 6 * 86400:
                with self.store.transaction():
                    self.store.set_setting("offset", 0)
                    self.store.set_setting("last_update", int(time.time()))
                offset = 0

            timeout = (
                ACTIVE_GETUPDATES_TIMEOUT_SECONDS
                if (
                    self.store.has_active_work()
                    or self._has_running_conversations
                    or self._proactive_idle_since
                )
                else IDLE_GETUPDATES_TIMEOUT_SECONDS
            )
            updates = self.telegram.request(
                "getUpdates",
                offset=offset,
                timeout=timeout,
                allowed_updates='["message","callback_query"]',
            )
            if isinstance(updates, list) and updates:
                valid_updates = [
                    item
                    for item in updates
                    if isinstance(item, dict) and type(item.get("update_id")) is int
                ]
                sorted_updates = sorted(valid_updates, key=lambda item: item["update_id"])
                if len(sorted_updates) > 1:
                    seen_ack = set()
                    for update in sorted_updates:
                        if update["update_id"] < offset:
                            continue
                        ack, _ = self._extract_valid_callback(update)
                        if ack and ack not in seen_ack:
                            seen_ack.add(ack)
                            try:
                                self.telegram.request("answerCallbackQuery", callback_query_id=ack)
                            except TelegramError:
                                pass
                    for update in sorted_updates:
                        self.apply(update, answer_callback=False)
                elif sorted_updates:
                    self.apply(sorted_updates[0])
                self.process_deliveries()
                self.poll_replies()
                self.drain_outbox()
        finally:
            self._in_tick = False


def configure_menu(telegram):
    """Register Telegram command menu and Menu button without blocking startup on transient errors."""
    try:
        telegram.request("setMyCommands", commands=json.dumps(BOT_COMMANDS, ensure_ascii=False))
        telegram.request("setChatMenuButton", menu_button=json.dumps({"type": "commands"}))
    except TelegramError as err:
        print(f"Failed to configure Telegram menu: {err}", file=sys.stderr)


def send_local_file(state_dir, path, caption, conversation_id):
    with closing(Store(state_dir)) as store:
        if conversation_id is None:
            conversation_id = store.setting("selected_conversation_id")
        if store.get_conversation_meta(conversation_id) is None:
            raise FileError("Choose an available Antigravity chat with /chats or provide a known --conversation-id.")
        try:
            token = read_token()
            telegram = Telegram(token)
            verified_bot_id(telegram)
        except (RuntimeError, TelegramError):
            raise FileError("Could not verify the paired Telegram bot.") from None
        with upload_lock(store.state_dir):
            message_id = send_file(token, OWNER_ID, path, telegram.redact(caption))
            try:
                with store.transaction():
                    row_id = store.enqueue_outbox(OWNER_ID, None, conversation_id=conversation_id)
                    store.mark_outbox_sent(row_id, message_id)
            except sqlite3.Error:
                raise FileError("Telegram delivered the file, but its reply routing could not be saved.") from None
        return message_id


def main():
    """CLI entrypoint for the single-instance Antigravity Telegram bridge."""
    if os.name == "nt":
        fcntl.ensure_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=DEFAULT_STATE, help="Private state directory")
    parser.add_argument("--send-file", type=Path, help="Send a local file to the paired Telegram owner")
    parser.add_argument("--caption", help="Caption for --send-file")
    parser.add_argument("--conversation-id", help="Antigravity chat for --send-file (defaults to the selected chat)")
    args = parser.parse_args()
    if args.send_file is None and (args.caption is not None or args.conversation_id is not None):
        parser.error("--caption and --conversation-id require --send-file")

    try:
        require_configuration()
    except RuntimeError as error:
        sys.exit(str(error))
    if os.name != "nt":
        os.umask(0o077)
    try:
        state_dir = ensure_private_dir(args.state)
    except RuntimeError as err:
        sys.exit(str(err))

    if args.send_file is not None:
        try:
            message_id = send_local_file(state_dir, args.send_file, args.caption or "", args.conversation_id)
        except FileError as error:
            sys.exit(str(error))
        except (OSError, RuntimeError, sqlite3.Error):
            sys.exit("Could not read the Antigravity Telegram chat routing state.")
        print(f"Sent Telegram file (message {message_id}).")
        return

    lock_path = state_dir / "bridge.lock"
    try:
        if os.name == "nt":
            lock_fd = fcntl.open_lock(lock_path)
        else:
            lock_fd = os.open(lock_path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    except OSError as err:
        sys.exit(f"Lock file cannot be opened safely: {err}")
    exit_code = 0
    with os.fdopen(lock_fd, "r+b" if os.name == "nt" else "w") as lock_file:
        try:
            verify_private_fd(lock_file.fileno(), "Lock file")
        except RuntimeError as err:
            sys.exit(str(err))

        client = AntigravityClient()
        if not client.ls_address:
            sys.exit("ANTIGRAVITY_LS_ADDRESS is not configured; launch via Antigravity sidecar")
        if os.name == "nt":
            if not client.csrf_token:
                sys.exit("ANTIGRAVITY_CSRF_TOKEN is not configured; launch via Antigravity sidecar")
            try:
                client.validate_sidecar()
            except AntigravityError as error:
                sys.exit(str(error))

        running = True
        parent_exited = False

        def _handle_signal(_signum, _frame):
            nonlocal running
            running = False

        def _handle_parent_exit():
            nonlocal running, parent_exited
            parent_exited = True
            running = False

        signal.signal(signal.SIGTERM, _handle_signal)
        signal.signal(signal.SIGINT, _handle_signal)

        watcher = ParentDeathWatcher(_handle_parent_exit)
        watcher.start()
        try:
            acquired = acquire_lock_with_retry(
                lock_file,
                should_stop=lambda: parent_exited or not running,
            )
            if parent_exited or not running:
                return
            if not acquired:
                sys.exit("Another Antigravity Telegram bridge holds the lock")

            try:
                token = read_token()
            except RuntimeError as error:
                sys.exit(str(error))
            if parent_exited or not running:
                return
            extra_secrets = (client.csrf_token,) if client.csrf_token else ()
            telegram = Telegram(token, extra_secrets=extra_secrets)
            if parent_exited or not running:
                return
            try:
                bot_id = verified_bot_id(telegram)
            except FileError as error:
                sys.exit(str(error))
            webhook = telegram.request("getWebhookInfo")
            if isinstance(webhook, dict) and webhook.get("url"):
                sys.exit("Telegram bot already has a webhook")
            configure_menu(telegram)

            store = Store(state_dir)
            bridge = Bridge(telegram, store, client, bot_id)

            try:
                while running:
                    try:
                        bridge.tick()
                        if (
                            not parent_exited
                            and getattr(bridge, "should_exit_for_restart", False) is True
                        ):
                            try:
                                count = getattr(bridge, "consecutive_ls_errors", 0)
                                msg = bridge._redact(
                                    f"LS health watchdog triggered restart after {count} consecutive errors"
                                )
                                print(msg, file=sys.stderr)
                            except OSError:
                                pass
                            exit_code = 1
                            running = False
                    except TelegramConflict:
                        sys.exit("Telegram reported another active ingress")
                    except KeyboardInterrupt:
                        running = False
                    except TelegramError:
                        for _ in range(5):
                            if not running:
                                break
                            time.sleep(1)
                    except Exception as err:
                        detail = bridge._redact(f"{type(err).__name__}: {err}")
                        print(f"Unexpected bridge error: {detail}", file=sys.stderr)
                        for _ in range(5):
                            if not running:
                                break
                            time.sleep(1)
            finally:
                store.close()
        finally:
            watcher.stop()
    if exit_code != 0:
        sys.exit(exit_code)


if __name__ == "__main__":
    main()
