import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from native_bridge import Bridge
from native_dispatch import ACTIVATION_KEY
from native_queue import Queue
from telegram_transport import TelegramError
from test_support import OWNER_ID, pair_test_bot

BOT_ID = 123
OWNER = {"id": OWNER_ID, "is_bot": False}
PRIVATE = {"id": OWNER_ID, "type": "private"}


class StubTelegram:
    redact = staticmethod(lambda text: text)

    def __init__(self):
        self.calls = []
        self.fail_method = None

    def request(self, method, **params):
        self.calls.append((method, params))
        if method == self.fail_method:
            raise TelegramError(method)
        return {"chat": PRIVATE, "message_id": len(self.calls) + 100}


class NativeBridgeTests(unittest.TestCase):
    def setUp(self):
        pair_test_bot(self)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.state = Path(self.temp_dir.name) / "native"
        self.queue = Queue(self.state)
        self.addCleanup(self.queue.db.close)
        self.threads = [{"thread_id": f"thread-{i}", "host_id": "host", "title": f"Project {i}"}
                        for i in range(10)]
        self.queue.registry(self.threads)
        self.telegram = StubTelegram()
        self.bridge = Bridge(self.telegram, self.queue, BOT_ID)

    def message(self, update_id, text, **fields):
        message = {"from": OWNER, "chat": PRIVATE, "message_id": update_id, "text": text}
        self.bridge.apply({"update_id": update_id, "message": message | fields})

    def choose(self, update_id, i):
        row = self.queue.db.execute("SELECT * FROM registry WHERE active=1 AND thread_id=?",
                                    (f"thread-{i}",)).fetchone()
        self.message(update_id, "/chat " + row["route"])

    def test_owner_only_plain_messages_and_callbacks(self):
        self.choose(1, 0)
        self.message(2, "foreign", **{"from": {"id": 2}})
        self.message(3, "group", chat={"id": OWNER_ID, "type": "supergroup"})
        self.message(4, "forwarded", forward_origin={})
        self.message(5, None, image={})
        other = self.queue.db.execute("SELECT * FROM registry WHERE thread_id='thread-1'").fetchone()
        self.bridge.apply({"update_id": 6, "callback_query": {
            "id": "cb", "from": {"id": 2}, "data": "chat:" + other["route"],
            "message": {"chat": PRIVATE, "from": {"id": BOT_ID}}}})
        self.assertIsNone(self.queue.next_pending())
        self.assertEqual(self.telegram.calls, [])
        self.message(7, "  Actual user text\n")
        row = self.queue.next_pending()
        self.assertEqual((row["user_id"], row["chat_id"], row["telegram_message_id"],
                          row["thread_id"], row["host_id"], row["text"]),
                         (OWNER_ID, OWNER_ID, 7, "thread-0", "host", "  Actual user text\n"))

    def test_bootstrap_cutoff_discards_older_pending_updates(self):
        self.bridge.ingress_floor = 100
        self.choose(1, 0)
        self.message(2, "/chats", date=99)
        self.bridge.apply({"update_id": 3, "callback_query": {
            "id": "old", "from": OWNER, "data": "page:0",
            "message": {"chat": PRIVATE, "from": {"id": BOT_ID}, "date": 99}}})
        self.message(4, "stale request", date=99)
        self.assertIsNone(self.queue.next_pending())
        self.assertIsNone(self.queue.claim_output())
        self.assertEqual(self.telegram.calls, [])
        self.message(5, "/chats", date=100)
        self.assertIsNotNone(self.queue.claim_output())

    def test_selector_paginates_and_keeps_stable_routes(self):
        self.message(1, "/chats")
        self.bridge.flush()
        keyboard = json.loads(self.telegram.calls[0][1]["reply_markup"])["inline_keyboard"]
        self.assertEqual(keyboard[0][0]["text"], "Project 0")
        self.assertEqual(keyboard[-1][0]["callback_data"], "page:1")
        self.telegram.fail_method = "answerCallbackQuery"
        callback_message = {"chat": PRIVATE, "from": {"id": BOT_ID}}
        self.bridge.apply({"update_id": 2, "callback_query": {
            "id": "cb1", "from": OWNER, "data": "page:1", "message": callback_message}})
        self.bridge.flush()
        keyboard = json.loads(self.telegram.calls[-1][1]["reply_markup"])["inline_keyboard"]
        self.assertEqual(keyboard[0][0]["text"], "Project 8")
        opaque = keyboard[0][0]["callback_data"]
        self.queue.registry(list(reversed(self.threads)))
        self.bridge.apply({"update_id": 3, "callback_query": {
            "id": "cb2", "from": OWNER, "data": opaque, "message": callback_message}})
        self.message(4, "Selected")
        self.assertEqual(self.queue.next_pending()["thread_id"], "thread-8")

    def test_restarts_preserve_offset_message_dedupe_and_claim(self):
        self.choose(1, 0)
        self.message(2, "once")
        first = self.queue.next_pending()["id"]
        self.queue.claim(first, {"marker": "id"})
        self.queue = Queue(self.state)
        self.addCleanup(self.queue.db.close)
        self.bridge = Bridge(self.telegram, self.queue, BOT_ID)
        self.message(2, "old update")
        self.message(3, "duplicate message", message_id=2)
        self.message(4, "blocked behind uncertain send")
        self.assertIsNone(self.queue.next_pending())
        self.assertIsNone(self.queue.claim(first))
        self.assertEqual([(row["id"], row["state"]) for row in self.queue.status()],
                         [(first, "claimed")])
        self.assertEqual(self.queue.db.execute("SELECT count(*) FROM inbox").fetchone()[0], 2)
        self.assertEqual(int(self.queue.setting("offset")), 5)
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.state / "queue.sqlite3").stat().st_mode & 0o777, 0o600)

    def test_reply_targets_original_chat_after_selection_switch(self):
        self.choose(1, 0)
        self.message(2, "first")
        id = self.queue.next_pending()["id"]
        self.queue.claim(id, {"marker": "m"})
        self.queue.delivered(id, {"threadId": "thread-0"})
        self.choose(3, 1)
        self.assertTrue(self.queue.reply(id, "Question?", {"event_id": "q"}, final=False))
        self.assertFalse(self.queue.reply(id, "duplicate", {"event_id": "q"}, final=False))
        self.assertTrue(self.queue.reply(id, "Final", {"event_id": "f"}))
        self.assertFalse(self.queue.reply(id, "duplicate", {"event_id": "f"}))
        while self.bridge.flush():
            pass
        out = self.queue.db.execute("SELECT * FROM outbox WHERE inbox_id=? ORDER BY id DESC", (id,)).fetchone()
        self.message(4, "follow up", reply_to_message={"from": {"id": BOT_ID},
                                                      "message_id": out["telegram_message_id"]})
        self.assertEqual(self.queue.next_pending()["thread_id"], "thread-0")

    def test_new_request_acknowledgment_is_once_and_follows_its_route(self):
        self.choose(1, 0)
        self.message(2, "Private task")
        id = self.queue.next_pending()["id"]
        self.message(3, "Duplicate update", message_id=2)
        self.choose(4, 1)
        while self.bridge.flush():
            pass
        acknowledgments = [row for row in self.queue.db.execute(
            "SELECT * FROM outbox WHERE inbox_id=?", (id,))]
        self.assertEqual(len(acknowledgments), 1)
        sent = acknowledgments[0]
        self.assertEqual((sent["text"], sent["thread_id"], sent["host_id"], sent["chat_id"], sent["state"]),
                         (f"Принял #{id} · Project 0", "thread-0", "host", OWNER_ID, "sent"))
        self.message(5, "Follow up", reply_to_message={"from": {"id": BOT_ID},
                                                     "message_id": sent["telegram_message_id"]})
        self.assertEqual(self.queue.db.execute(
            "SELECT thread_id FROM inbox WHERE telegram_message_id=5").fetchone()[0], "thread-0")

    def test_live_project_scope_filters_selector_requests_and_outbox(self):
        self.queue.registry([self.threads[0] | {"host_id": "local"}, self.threads[1]])
        self.choose(1, 0)
        with self.queue.db:
            self.queue.set_setting(ACTIVATION_KEY, json.dumps({"after_id": 0, "at": 100}))
        self.bridge.routes = {}
        self.message(2, "Out of scope", date=100)
        self.message(3, "/chats")
        while self.bridge.flush():
            pass
        self.assertIsNone(self.queue.next_pending())
        self.assertEqual(self.queue.db.execute(
            "SELECT state FROM outbox WHERE thread_id='thread-0'").fetchone()[0], "skipped")
        self.assertTrue(all("Project 0" not in params["text"] for _, params in self.telegram.calls))

        self.bridge.routes = {"thread-0": "Project 0", "thread-1": "Project 1"}
        self.message(4, "/chats")
        self.bridge.flush()
        buttons = json.loads(self.telegram.calls[-1][1]["reply_markup"])["inline_keyboard"]
        self.assertEqual([row[0]["text"] for row in buttons], ["Project 0"])
        self.message(5, "Earlier Telegram text", date=99)
        self.assertIsNone(self.queue.next_pending())
        self.message(6, "Fresh Telegram text", date=100)
        self.assertEqual(self.queue.next_pending()["text"], "Fresh Telegram text")

    def test_close_requires_new_private_owner_command_and_scoped_bridge(self):
        self.bridge.routes = {"thread-0": "Project 0"}
        with self.queue.db:
            self.queue.set_setting(ACTIVATION_KEY, json.dumps({"after_id": 0, "at": 100}))
        with patch("native_bridge.close_uncertain", return_value=True) as close:
            self.message(1, "/close 2", date=101, **{"from": {"id": 2}})
            self.message(2, "/close 2", date=99)
            self.message(3, "/close 2", date=101, chat={"id": OWNER_ID, "type": "group"})
            self.message(4, "/close 1234567890123456789", date=101)
            close.assert_not_called()
            self.message(5, "/close 2", date=101)
            close.assert_called_once_with(self.queue, self.bridge.routes, 2, self.bridge.history)

    def test_notification_is_deduplicated_after_restart_and_replies_to_original_chat(self):
        threads = [thread | {"host_id": "local"} for thread in self.threads]
        self.queue.registry([threads[0] | {"title": "Private title"}, *threads[1:]])
        self.assertTrue(self.queue.notify("thread-0", "local", "turn-1", "completed"))
        self.bridge.flush()
        notification = self.telegram.calls[0][1]
        self.assertEqual(notification["chat_id"], OWNER_ID)
        self.assertEqual(notification["text"], "Задача в Codex завершена. Результат в чате Codex.")
        out = self.queue.db.execute("SELECT telegram_message_id FROM outbox").fetchone()

        self.queue = Queue(self.state)
        self.addCleanup(self.queue.db.close)
        self.bridge = Bridge(self.telegram, self.queue, BOT_ID)
        self.assertFalse(self.queue.notify("thread-0", "local", "turn-1", "completed"))
        self.assertFalse(self.bridge.flush())

        self.choose(1, 1)
        self.message(2, "follow up", reply_to_message={"from": {"id": BOT_ID},
                                                       "message_id": out["telegram_message_id"]})
        pending = self.queue.next_pending()
        self.assertEqual((pending["thread_id"], pending["host_id"]), ("thread-0", "local"))

    def test_notification_rejects_inactive_and_unregistered_routes_and_external_recipients(self):
        local = [thread | {"host_id": "local"} for thread in self.threads]
        remote = self.threads[1] | {"host_id": "remote"}
        self.queue.registry(local)
        self.queue.registry([*local[1:], remote])
        self.assertFalse(self.queue.notify("thread-0", "local", "turn-1", "decision"))
        self.assertFalse(self.queue.notify("unknown-thread", "local", "turn-1", "decision"))
        self.assertFalse(self.queue.notify("thread-1", "remote", "turn-1", "decision"))
        with self.assertRaises(TypeError):
            self.queue.notify("thread-1", "local", "turn-1", "decision", chat_id=9)
        self.assertFalse(self.bridge.flush())

        self.assertTrue(self.queue.notify("thread-1", "local", "turn-1", "decision", item_id="question"))
        self.assertFalse(self.queue.notify("thread-1", "local", "turn-1", "decision", item_id="question"))
        self.assertTrue(self.queue.notify("thread-1", "local", "turn-1", "completed"))
        self.bridge.flush()
        self.assertEqual(self.telegram.calls[0][1]["text"],
                         "В Codex нужно ваше решение. Откройте чат Codex, чтобы увидеть вопрос.")

    def test_notification_outbox_failure_rolls_back_dedupe_claim(self):
        self.queue.registry([self.threads[0] | {"host_id": "local"}])
        self.queue.db.execute("""
            CREATE TRIGGER reject_notification BEFORE INSERT ON outbox
            BEGIN SELECT RAISE(ABORT, 'test output failure'); END
        """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.queue.notify("thread-0", "local", "turn-1", "completed")
        self.queue.db.execute("DROP TRIGGER reject_notification")
        self.assertTrue(self.queue.notify("thread-0", "local", "turn-1", "completed"))

    def test_registry_removal_invalidates_pending_request_and_old_reply(self):
        self.choose(1, 0)
        self.bridge.flush()
        self.message(2, "pending")
        id = self.queue.next_pending()["id"]
        self.queue.registry(self.threads[1:])
        self.assertIsNone(self.queue.next_pending())
        self.assertIsNone(self.queue.claim(id))
        self.choose(3, 1)
        self.message(4, "old reply", reply_to_message={"from": {"id": BOT_ID}, "message_id": 101})
        self.assertIsNone(self.queue.next_pending())

    def test_native_receipt_must_confirm_destination_and_claim_can_be_closed(self):
        self.choose(1, 0)
        self.message(2, "first")
        self.message(3, "second")
        id = self.queue.next_pending()["id"]
        self.queue.claim(id, {"marker": "m"})
        with self.assertRaises(ValueError):
            self.queue.delivered(id, {"threadId": "thread-1"})
        self.assertIsNone(self.queue.next_pending())
        self.assertTrue(self.queue.close_request(id, "Owner confirmed abandonment"))
        self.assertEqual(self.queue.next_pending()["telegram_message_id"], 3)
        self.assertIsNone(self.queue.claim(id))

    def test_historical_reply_cannot_change_host(self):
        self.choose(1, 0)
        self.bridge.flush()
        self.queue.registry([self.threads[0] | {"host_id": "another-host"}])
        fresh = self.queue.db.execute("SELECT route FROM registry WHERE active=1").fetchone()
        self.message(2, "/chat " + fresh["route"])
        self.message(3, "old reply", reply_to_message={"from": {"id": BOT_ID}, "message_id": 101})
        self.assertIsNone(self.queue.next_pending())
        self.message(4, "new explicitly selected route")
        self.assertEqual(self.queue.next_pending()["host_id"], "another-host")

    def test_malformed_or_ambiguous_outbox_is_never_resent(self):
        with self.queue.db:
            self.queue.output(9, "forbidden")
            self.queue.output(OWNER_ID, "ambiguous")
            self.queue.db.execute("INSERT INTO outbox(chat_id,text,markup) VALUES(?,?,?)",
                                  (OWNER_ID, "malformed", "{"))
        self.telegram.fail_method = "sendMessage"
        while self.bridge.flush():
            pass
        self.assertEqual(len(self.telegram.calls), 1)
        self.assertEqual(self.telegram.calls[0][1]["chat_id"], OWNER_ID)
        self.assertTrue(all(row["state"] == "claimed" for row in self.queue.db.execute("SELECT * FROM outbox")))
        self.assertFalse(self.bridge.flush())


if __name__ == "__main__":
    unittest.main()
