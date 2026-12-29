"""The single Telegram poller. The event watcher handles native Codex dispatch."""

import argparse
import json
import os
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

LOCK = Path.home() / ".local/state/codex-telegram-bridge/bridge.lock"
HELP = (
    "/chats — Choose a Codex project chat\n"
    "/chat — Show the selected chat\n"
    "/status — Show the status of recent requests\n"
    "/close N — Close a request with unconfirmed delivery after checking the Codex chat\n"
    "/help — Show this help\n\n"
    "Plain text goes to the selected chat. "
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

    def message(self, message):
        if (not self.current_message(message)
                or not owner_private(message.get("from", {}), message.get("chat", {}))):
            return
        body = message.get("text")
        message_id = message.get("message_id")
        if (not isinstance(body, str) or not body.strip() or type(message_id) is not int
                or FORWARD_FIELDS.intersection(message)):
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

        if "external_reply" in message or "reply_to_story" in message:
            return
        if self.routes is not None and not self.fresh(message):
            return
        if "reply_to_message" in message:
            reply = message["reply_to_message"]
            if not isinstance(reply, dict) or type(reply.get("message_id")) is not int:
                return
            sender = reply.get("from")
            if not isinstance(sender, dict) or sender.get("id") != self.bot_id:
                return
            sent = self.queue.db.execute("""
                SELECT registry.route FROM outbox
                JOIN registry USING(thread_id,host_id)
                WHERE chat_id=? AND telegram_message_id=? AND state='sent' AND registry.active=1
            """, (OWNER_ID, reply.get("message_id"))).fetchone()
            row = self.route(sent["route"]) if sent else None
        else:
            row = self.route(self.queue.setting("selected"))
        if row is None:
            self.queue.output(OWNER_ID, "Use /chats to choose an available chat.")
            return
        request = self.queue.db.execute("""
            INSERT OR IGNORE INTO inbox(user_id,chat_id,telegram_message_id,thread_id,host_id,text)
            VALUES(?,?,?,?,?,?) RETURNING id
        """, (OWNER_ID, OWNER_ID, message_id, row["thread_id"], row["host_id"], body)).fetchone()
        if request is not None:
            title = safe_title(row["title"])
            self.queue.output(OWNER_ID, f"Received #{request['id']} · {title}",
                              row["thread_id"], row["host_id"], inbox_id=request["id"])

    def apply(self, update):
        update_id = update.get("update_id")
        if type(update_id) is not int:
            raise ValueError("Telegram update has no integer id")
        callback = update.get("callback_query")
        acknowledgment = None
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
            elif "message" in update:
                self.message(update["message"])
            self.queue.set_setting("offset", update_id + 1)
            self.queue.set_setting("last_update", int(time.time()))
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


def main():
    from native_alerts import current_routes, read_config

    if os.name == "nt":
        fcntl.ensure_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    try:
        require_configuration()
    except RuntimeError as error:
        sys.exit(str(error))
    if os.name == "nt":
        try:
            handle = os.fdopen(fcntl.open_lock(LOCK), "r+b")
        except OSError:
            sys.exit("The Codex Telegram poller lock is not private or could not be opened.")
    else:
        os.umask(0o077)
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
        me = telegram.request("getMe")
        if me.get("username", "").lower() != BOT_USERNAME.lower():
            sys.exit("Unexpected Telegram bot identity")
        if telegram.request("getWebhookInfo").get("url"):
            sys.exit("Telegram bot already has a webhook")
        ingress_floor = config["activated_at_ms"] // 1000 + 1
        bridge = Bridge(telegram, Queue(), me["id"], routes={}, ingress_floor=ingress_floor)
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
