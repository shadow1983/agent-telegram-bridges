"""The single Telegram poller. The event watcher handles native Codex dispatch."""

import argparse
from contextlib import closing, suppress
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

if os.name == "nt":
    import winbridge as fcntl
else:
    import fcntl

from native_content import safe_title
from native_dispatch import ACTIVATION_KEY, HISTORY, close_uncertain
from native_queue import Queue, STATE
from telegram_transport import BOT_USERNAME, OWNER_ID, Telegram, TelegramConflict, TelegramError, read_token, require_configuration
from telegram_files import FileError, attachment_text, has_attachment, send_file, upload_lock

LOCK = Path.home() / ".local/state/codex-telegram-bridge/bridge.lock"
HELP = (
    "/chats — Choose a Codex project chat\n"
    "/chat — Show the selected chat\n"
    "/status — Show the status of recent requests\n"
    "/close N — Close a request with unconfirmed delivery after checking the Codex chat\n"
    "/help — Show this help\n\n"
    "Text and file attachments go to the selected chat. "
    "To continue in another chat, reply to a bot message from that chat. "
    "If the chat is busy, the request stays queued. "
    "Approve actions and respond to app prompts in Codex."
)
PAGE_SIZE = 8
FORWARD_FIELDS = {"forward_origin", "forward_date", "forward_from", "forward_from_chat",
                  "forward_sender_name", "forward_from_message_id", "forward_signature",
                  "is_automatic_forward", "via_bot", "sender_chat"}


def owner_private(sender, chat):
    return (OWNER_ID > 0 and isinstance(sender, dict) and isinstance(chat, dict)
            and type(sender.get("id")) is int and sender["id"] == OWNER_ID
            and sender.get("is_bot") is False
            and type(chat.get("id")) is int and chat["id"] == OWNER_ID
            and chat.get("type") == "private")


def verified_bot_id(telegram):
    me = telegram.request("getMe")
    if (not isinstance(me, dict) or not isinstance(me.get("username"), str)
            or me["username"].lower() != BOT_USERNAME.lower() or type(me.get("id")) is not int):
        raise FileError("Unexpected Telegram bot identity")
    return me["id"]


class Bridge:
    def __init__(self, telegram, queue, bot_id, routes=None, *, history=HISTORY, ingress_floor=None):
        self.telegram = telegram
        self.queue = queue
        self.bot_id = bot_id
        self.routes = routes
        self.history = history
        self.ingress_floor = ingress_floor

    def current_message(self, message):
        date = message.get("date")
        return self.ingress_floor is None or (type(date) is int and date >= self.ingress_floor)

    def fresh(self, message):
        activation = self.queue.setting(ACTIVATION_KEY)
        date = message.get("date")
        return activation is not None and type(date) is int and date >= json.loads(activation)["at"]

    def eligible(self, row):
        return row is not None and (self.routes is None or
                                    (row["host_id"] == "local" and row["thread_id"] in self.routes))

    def route(self, route):
        row = self.queue.db.execute("SELECT * FROM registry WHERE active=1 AND route=?", (route,)).fetchone()
        return row if self.eligible(row) else None

    def selector(self, page=0):
        rows = [row for row in self.queue.db.execute("SELECT * FROM registry WHERE active=1 ORDER BY rank")
                if self.eligible(row)]
        count = len(rows)
        if not count:
            self.queue.output(OWNER_ID, "The chat list is still updating. Try /chats again later.")
            return
        page = min(page, (count - 1) // PAGE_SIZE)
        rows = rows[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
        buttons = [[{"text": safe_title(row["title"]), "callback_data": "chat:" + row["route"]}]
                   for row in rows]
        navigation = []
        if page:
            navigation.append({"text": "←", "callback_data": f"page:{page - 1}"})
        if (page + 1) * PAGE_SIZE < count:
            navigation.append({"text": "→", "callback_data": f"page:{page + 1}"})
        if navigation:
            buttons.append(navigation)
        self.queue.output(OWNER_ID, "Choose a Codex chat", markup={"inline_keyboard": buttons})

    def select(self, route):
        row = self.route(route)
        if row is None:
            self.queue.output(OWNER_ID, "This chat is unavailable. Try /chats.")
            return
        self.queue.set_setting("selected", route)
        self.queue.output(OWNER_ID, f"Codex chat · {safe_title(row['title'])}", row["thread_id"], row["host_id"])

    def valid_message(self, message):
        return (isinstance(message, dict) and self.current_message(message)
                and owner_private(message.get("from"), message.get("chat"))
                and type(message.get("message_id")) is int and not FORWARD_FIELDS.intersection(message))

    def message(self, message):
        if not self.valid_message(message):
            return
        body = message.get("text")
        if not isinstance(body, str) or not body.strip():
            return
        command, _, arg = body.strip().partition(" ")
        if command.startswith("/"):
            command, _, bot = command.partition("@")
            if bot and bot.lower() != BOT_USERNAME.lower():
                return
            if command == "/chats":
                self.selector()
            elif command == "/chat" and arg.strip():
                self.select(arg.strip())
            elif command == "/chat":
                row = self.route(self.queue.setting("selected"))
                text = f"Codex chat · {safe_title(row['title'])}" if row else "Use /chats to choose a chat."
                self.queue.output(OWNER_ID, text, row["thread_id"] if row else None,
                                  row["host_id"] if row else None)
            elif command == "/status":
                rows = self.queue.db.execute("""
                    SELECT id,state,thread_id,host_id,
                           CASE WHEN json_valid(evidence) THEN json_extract(evidence,'$.uncertain') END AS uncertain
                    FROM inbox WHERE user_id=? AND chat_id=? ORDER BY id DESC
                """, (OWNER_ID, OWNER_ID))
                labels = {"new": "queued", "claimed": "awaiting delivery confirmation",
                          "delivered": "awaiting reply", "answered": "reply ready",
                          "stale": "chat unavailable", "closed": "closed"}
                lines = []
                for row in rows:
                    if self.eligible(row):
                        label = "delivery unconfirmed" if row["state"] == "claimed" and row["uncertain"] else labels[row["state"]]
                        lines.append(f"{row['id']} — {label}")
                        if len(lines) == 8:
                            break
                status = "\n".join(lines)
                self.queue.output(OWNER_ID, status or "The queue is empty.")
            elif command == "/close":
                number = arg.strip()
                if self.routes is None or not self.fresh(message):
                    return
                if not number.isascii() or not number.isdecimal() or len(number) > 18:
                    self.queue.output(OWNER_ID, "Include the request number. For example, /close 12.")
                    return
                try:
                    closed = close_uncertain(self.queue, self.routes, int(number), self.history)
                except (OSError, sqlite3.Error, ValueError):
                    closed = False
                text = f"Request #{int(number)} is closed." if closed else "This request cannot be closed through Telegram right now."
                self.queue.output(OWNER_ID, text)
            else:
                self.queue.output(OWNER_ID, HELP)
            return

        row, error = self.message_target(message)
        if error:
            self.queue.output(OWNER_ID, error)
        if row is not None:
            self.enqueue_message(message["message_id"], row, body)

    def message_target(self, message):
        if ("external_reply" in message or "reply_to_story" in message
                or (self.routes is not None and not self.fresh(message))):
            return None, None
        if "reply_to_message" in message:
            reply_id = self.bot_reply_id(message)
            if reply_id is None:
                return None, None
            sent = self.queue.db.execute("""
                SELECT registry.route FROM outbox
                JOIN registry USING(thread_id,host_id)
                WHERE chat_id=? AND telegram_message_id=? AND state='sent' AND registry.active=1
            """, (OWNER_ID, reply_id)).fetchone()
            row = self.route(sent["route"]) if sent else None
        else:
            row = self.route(self.queue.setting("selected"))
        if row is None:
            return None, "Use /chats to choose an available chat."
        return row, None

    def bot_reply_id(self, message):
        reply = message.get("reply_to_message")
        if isinstance(reply, dict) and type(reply.get("message_id")) is int:
            sender = reply.get("from")
            if isinstance(sender, dict) and sender.get("id") == self.bot_id:
                return reply["message_id"]
        return None

    def wait_for_upload_receipt(self, update_id, message, is_attachment):
        if (self.bot_reply_id(message) is None or not self.valid_message(message)
                or "external_reply" in message or "reply_to_story" in message):
            return
        text = message.get("text")
        if not is_attachment and (not isinstance(text, str) or not text.strip() or text.strip().startswith("/")):
            return
        if (update_id < int(self.queue.setting("offset", 0))
                or (self.routes is not None and not self.fresh(message))):
            return
        try:
            # A local upload may be visible in Telegram before its reply route is committed.
            with upload_lock(self.queue.state):
                pass
        except FileError as error:
            raise TelegramError(str(error)) from None

    def enqueue_message(self, message_id, row, body):
        request = self.queue.db.execute("""
            INSERT OR IGNORE INTO inbox(user_id,chat_id,telegram_message_id,thread_id,host_id,text)
            VALUES(?,?,?,?,?,?) RETURNING id
        """, (OWNER_ID, OWNER_ID, message_id, row["thread_id"], row["host_id"], body)).fetchone()
        if request is not None:
            title = safe_title(row["title"])
            self.queue.output(OWNER_ID, f"Received #{request['id']} · {title}",
                              row["thread_id"], row["host_id"], inbox_id=request["id"])
        return request is not None

    def prepare_attachment(self, update_id, message):
        if update_id < int(self.queue.setting("offset", 0)) or not self.valid_message(message):
            return None, None, None
        duplicate = self.queue.db.execute("""
            SELECT 1 FROM inbox WHERE chat_id=? AND telegram_message_id=?
        """, (OWNER_ID, message["message_id"])).fetchone()
        if duplicate:
            return None, None, None
        row, error = self.message_target(message)
        if row is None:
            return None, None, error
        try:
            path = self.telegram.receive_file(message, self.queue.state / "downloads")
        except FileError as error:
            return None, None, f"Could not receive the attachment. {error}"
        return row["route"], path, None

    def apply(self, update):
        update_id = update.get("update_id")
        if type(update_id) is not int:
            raise ValueError("Telegram update has no integer id")
        callback = update.get("callback_query")
        message = update.get("message")
        acknowledgment = None
        is_attachment = not callback and isinstance(message, dict) and has_attachment(message)
        if not callback and isinstance(message, dict):
            self.wait_for_upload_receipt(update_id, message, is_attachment)
        route, path, error = self.prepare_attachment(update_id, message) if is_attachment else (None, None, None)
        retained = False
        try:
            with self.queue.db:
                self.queue.db.execute("BEGIN IMMEDIATE")
                if update_id < int(self.queue.setting("offset", 0)):
                    return
                if callback:
                    message = callback.get("message", {})
                    if (self.current_message(message)
                            and owner_private(callback.get("from", {}), message.get("chat", {}))
                            and message.get("from", {}).get("id") == self.bot_id):
                        acknowledgment = callback.get("id")
                        data = callback.get("data")
                        if isinstance(data, str):
                            kind, _, value = data.partition(":")
                            if kind == "chat" and len(value) == 32:
                                self.select(value)
                            if kind == "page" and len(value) <= 6 and value.isascii() and value.isdecimal():
                                self.selector(int(value))
                elif is_attachment:
                    if path is not None:
                        row = self.route(route)
                        if row is None:
                            error = "The attachment's chat is unavailable. Use /chats to choose a chat."
                        else:
                            body = attachment_text(path, message.get("caption"))
                            thread_id = row["thread_id"]
                            if (row["host_id"] == "local" and isinstance(thread_id, str)
                                    and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,199}", thread_id)):
                                body = f"For an explicitly requested file reply, use `--thread-id {thread_id}`.\n{body}"
                            retained = self.enqueue_message(message["message_id"], row, body)
                    if error:
                        self.queue.output(OWNER_ID, error)
                elif "message" in update:
                    self.message(message)
                self.queue.set_setting("offset", update_id + 1)
                self.queue.set_setting("last_update", int(time.time()))
            if retained:
                path = None
        finally:
            if path is not None:
                with suppress(OSError):
                    path.unlink(missing_ok=True)
                    path.parent.rmdir()
        if acknowledgment:
            try:
                self.telegram.request("answerCallbackQuery", callback_query_id=acknowledgment)
            except TelegramError:
                pass

    def flush(self):
        row = self.queue.claim_output()
        if row is None:
            return False
        if row["state"] == "skipped":
            return True
        scoped = self.routes is not None and (row["thread_id"] is not None or row["host_id"] is not None)
        active = self.queue.db.execute("""
            SELECT 1 FROM registry WHERE active=1 AND thread_id=? AND host_id=?
        """, (row["thread_id"], row["host_id"])).fetchone() if scoped else None
        if scoped and (active is None or not self.eligible(row)):
            with self.queue.db:
                self.queue.db.execute("UPDATE outbox SET state='skipped' WHERE id=?", (row["id"],))
            return True
        try:
            if (row["chat_id"] != OWNER_ID or not isinstance(row["text"], str)
                    or not row["text"] or len(row["text"]) > 1900
                    or (row["markup"] and not isinstance(json.loads(row["markup"]), dict))):
                raise ValueError("Invalid outbox row")
            params = {"chat_id": OWNER_ID, "text": self.telegram.redact(row["text"]),
                      "link_preview_options": '{"is_disabled":true}'}
            if row["markup"]:
                params["reply_markup"] = self.telegram.redact(row["markup"])
            result = self.telegram.request("sendMessage", **params)
            if (not isinstance(result, dict) or result.get("chat", {}).get("id") != OWNER_ID
                    or type(result.get("message_id")) is not int):
                raise ValueError("Unverified Telegram delivery receipt")
        except (ValueError, TelegramError):
            # The failed request may already have been posted. Preserve it for inspection.
            print(f"Telegram output {row['id']} requires inspection", file=sys.stderr)
            return True
        with self.queue.db:
            self.queue.db.execute("""
                UPDATE outbox SET state='sent',telegram_message_id=? WHERE id=?
            """, (result["message_id"], row["id"]))
        return True

    def tick(self):
        while self.flush():
            pass
        if time.time() - int(self.queue.setting("last_update", 0)) >= 6 * 86400:
            with self.queue.db:
                self.queue.set_setting("offset", 0)
        updates = self.telegram.request(
            "getUpdates", offset=int(self.queue.setting("offset", 0)), timeout=3,
            allowed_updates='["message","callback_query"]')
        for update in sorted(updates, key=lambda item: item["update_id"]):
            self.apply(update)


def send_local_file(path, caption, thread_id):
    from native_alerts import current_routes

    try:
        routes = current_routes(STATE)
        queue = Queue(STATE)
    except (OSError, RuntimeError, sqlite3.Error, ValueError):
        raise FileError("Codex Telegram state is unavailable. Run the installer to diagnose setup.") from None
    with closing(queue.db):
        if thread_id is None:
            row = queue.db.execute("""
                SELECT thread_id FROM registry WHERE active=1 AND host_id='local' AND route=?
            """, (queue.setting("selected"),)).fetchone()
        else:
            row = queue.db.execute("""
                SELECT thread_id FROM registry WHERE active=1 AND host_id='local' AND thread_id=?
            """, (thread_id,)).fetchone()
        if row is None or row["thread_id"] not in routes:
            raise FileError("Choose an available Codex chat with /chats or provide an eligible --thread-id.")
        try:
            token = read_token()
            telegram = Telegram(token)
            verified_bot_id(telegram)
        except (RuntimeError, TelegramError):
            raise FileError("Could not verify the paired Telegram bot.") from None
        with upload_lock(queue.state):
            message_id = send_file(token, OWNER_ID, path, telegram.redact(caption))
            try:
                with queue.db:
                    queue.db.execute("""
                        INSERT INTO outbox(chat_id,thread_id,host_id,state,telegram_message_id)
                        VALUES(?,?,'local','sent',?)
                    """, (OWNER_ID, row["thread_id"], message_id))
            except sqlite3.Error:
                raise FileError("Telegram delivered the file, but its reply routing could not be saved.") from None
        return message_id


def main():
    from native_alerts import current_routes, read_config

    if os.name == "nt":
        fcntl.ensure_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--send-file", type=Path, help="Send a local file to the paired Telegram owner")
    parser.add_argument("--caption", help="Caption for --send-file")
    parser.add_argument("--thread-id", help="Codex chat for --send-file (defaults to the selected chat)")
    args = parser.parse_args()
    if args.send_file is None and (args.caption is not None or args.thread_id is not None):
        parser.error("--caption and --thread-id require --send-file")
    try:
        require_configuration()
    except RuntimeError as error:
        sys.exit(str(error))
    if os.name != "nt":
        os.umask(0o077)
    if args.send_file is not None:
        try:
            message_id = send_local_file(args.send_file, args.caption or "", args.thread_id)
        except FileError as error:
            sys.exit(str(error))
        except sqlite3.Error:
            sys.exit("Could not read the Codex Telegram chat routing state.")
        print(f"Sent Telegram file (message {message_id}).")
        return
    if os.name == "nt":
        try:
            handle = os.fdopen(fcntl.open_lock(LOCK), "r+b")
        except OSError:
            sys.exit("The Codex Telegram poller lock is not private or could not be opened.")
    else:
        LOCK.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        handle = LOCK.open("a")
    with handle as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit("Another Codex Telegram poller holds the lock")
        try:
            config = read_config(STATE)
            telegram = Telegram(read_token())
        except (OSError, RuntimeError, ValueError):
            sys.exit("Codex Telegram state or credentials are unavailable. Run the installer to diagnose setup.")
        try:
            bot_id = verified_bot_id(telegram)
        except FileError as error:
            sys.exit(str(error))
        if telegram.request("getWebhookInfo").get("url"):
            sys.exit("Telegram bot already has a webhook")
        ingress_floor = config["activated_at_ms"] // 1000 + 1
        bridge = Bridge(telegram, Queue(), bot_id, routes={}, ingress_floor=ingress_floor)
        while True:
            try:
                bridge.routes = current_routes(STATE)
            except (OSError, RuntimeError, sqlite3.Error, ValueError):
                time.sleep(5)
                continue
            try:
                bridge.tick()
            except TelegramConflict:
                sys.exit("Telegram reported another active ingress")
            except TelegramError:
                time.sleep(5)


if __name__ == "__main__":
    main()
