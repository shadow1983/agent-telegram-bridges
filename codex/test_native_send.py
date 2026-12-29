from contextlib import asynccontextmanager
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import native_send
from native_dispatch import ACTIVATION_KEY, close_uncertain, resolve_local
from native_queue import Queue
from test_support import OWNER_ID, pair_test_bot

THREAD = "00000000-0000-4000-8000-000000000001"
BODY = "  An exact user request\n'\n"


class FakeAppServer:
    def __init__(self, test):
        self.test = test
        self.calls = []
        self.before_resume = "notLoaded"
        self.after_resume = "idle"
        self.fail_start = False
        self.decision = None
        self.active_writer = False
        self.mismatched_queue_text = False

    async def send(self, message):
        self.calls.append((message["method"], None))

    async def call(self, method, params):
        self.calls.append((method, params))
        if method == "initialize":
            return {"codexHome": str(self.test.root)}
        if method in ("thread/read", "thread/resume"):
            if method == "thread/resume" and self.active_writer:
                raise native_send.NativeWriterBusy("Busy")
            state = self.before_resume if method == "thread/read" else self.after_resume
            return {"thread": {"id": THREAD, "cwd": str(self.test.root), "originator": "Codex Desktop",
                               "ephemeral": False, "status": {"type": state}}}
        if method == "turn/start":
            if self.fail_start:
                raise native_send.NativeError("Uncertain result")
            return {"turn": {"id": "new-turn"}}
        if method == "thread/queue/add":
            input = [{"type": "text", "text": params["input"][0]["text"], "text_elements": []}]
            if self.mismatched_queue_text:
                input = [{"type": "text", "text": "Different"}]
            return {"queuedSubmission": {"id": "queue-id", "clientUserMessageId": params["clientUserMessageId"],
                                         "input": input}}
        raise AssertionError(method)

    async def await_turn(self, thread_id, turn_id):
        self.calls.append(("await", (thread_id, turn_id)))
        if self.decision:
            raise native_send.NativeDecision(self.decision, {"threadId": thread_id, "turnId": turn_id})


class NativeSendTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        pair_test_bot(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "queue"
        self.queue = Queue(self.path)
        self.addCleanup(self.queue.db.close)
        self.queue.registry([{"thread_id": THREAD, "host_id": "local", "title": "Project"}])
        self.history = sqlite3.connect(self.root / "thread_history_1.sqlite")
        self.addCleanup(self.history.close)
        self.history.executescript("""
            CREATE TABLE thread_turns(thread_id, turn_id, rollout_ordinal, status, first_user_item_id, final_agent_item_id);
            CREATE TABLE thread_items(thread_id, turn_id, item_id, rollout_ordinal, item_type, item_json);
            INSERT INTO thread_turns VALUES('00000000-0000-4000-8000-000000000001','baseline',10,'completed',NULL,NULL);
        """)
        self.legacy = self.inbox(1)
        native_send.activate(self.queue)
        self.id = self.inbox(2)
        self.server = FakeAppServer(self)
        self.scope = ({THREAD: "Project"}, {THREAD: str(self.root)})
        scope_patch = patch("native_send.scope_and_roots", return_value=self.scope)
        scope_patch.start()
        self.addCleanup(scope_patch.stop)
        server_patch = patch("native_send.app_server", self.app_server)
        server_patch.start()
        self.addCleanup(server_patch.stop)

    @asynccontextmanager
    async def app_server(self, cwd):
        self.assertEqual(cwd, str(self.root))
        yield self.server

    def inbox(self, telegram_id):
        with self.queue.db:
            return self.queue.db.execute("""
                INSERT INTO inbox(user_id,chat_id,telegram_message_id,thread_id,host_id,text)
                VALUES(?,?,?,?,'local',?) RETURNING id
            """, (OWNER_ID, OWNER_ID, telegram_id, THREAD, BODY)).fetchone()[0]

    async def test_sends_exact_project_once_without_permission_overrides(self):
        self.assertEqual(native_send.pending_requests(self.path, self.root),
                         [(self.id, THREAD, ("baseline", "completed"))])
        self.assertEqual(await native_send.start_one(self.queue, self.path, self.root, self.id), 0)
        calls = self.server.calls
        self.assertEqual(calls[2], ("thread/read", {"threadId": THREAD, "includeTurns": False}))
        self.assertEqual(calls[3], ("thread/resume", {"threadId": THREAD, "excludeTurns": True}))
        method, params = calls[4]
        self.assertEqual(method, "turn/start")
        self.assertEqual(set(params), {"threadId", "clientUserMessageId", "input"})
        self.assertEqual(params["threadId"], THREAD)
        self.assertTrue(params["input"][0]["text"].endswith("\n\n" + BODY))
        self.assertIn(params["clientUserMessageId"], params["input"][0]["text"])
        self.assertEqual(calls[5], ("await", (THREAD, "new-turn")))
        states = list(self.queue.db.execute("SELECT state,evidence FROM inbox ORDER BY id"))
        self.assertEqual([row["state"] for row in states], ["stale", "delivered"])
        self.assertEqual(json.loads(states[1]["evidence"])["delivery"]["turnId"], "new-turn")
        self.assertEqual(await native_send.start_one(self.queue, self.path, self.root, self.id), 0)
        self.assertEqual(len(calls), 6)

    async def test_busy_or_unconfirmed_route_never_claims(self):
        with self.history:
            self.history.execute("UPDATE thread_turns SET status='inProgress'")
        self.assertEqual(native_send.pending_requests(self.path, self.root), [])
        self.assertEqual(await native_send.start_one(self.queue, self.path, self.root, self.id), 0)
        self.assertEqual(self.server.calls, [])
        with self.history:
            self.history.execute("UPDATE thread_turns SET status='completed'")
        self.server.after_resume = "active"
        self.assertEqual(await native_send.start_one(self.queue, self.path, self.root, self.id),
                         native_send.TEMPORARY)
        self.assertEqual(self.queue.next_pending()["id"], self.id)
        self.assertFalse(any(method == "turn/start" for method, _ in self.server.calls))
        self.assertEqual(await native_send.start_one(self.queue, self.path, self.root, self.id),
                         native_send.TEMPORARY)
        notifications = self.queue.db.execute("SELECT text FROM outbox WHERE inbox_id=?", (self.id,)).fetchall()
        self.assertEqual(len(notifications), 1)
        self.assertIn("в очереди", notifications[0]["text"])

    async def test_existing_writer_queues_once_without_starting_a_turn(self):
        self.server.active_writer = True
        self.assertEqual(await native_send.start_one(self.queue, self.path, self.root, self.id), 0)
        method, params = self.server.calls[-1]
        self.assertEqual(method, "thread/queue/add")
        self.assertEqual(params["threadId"], THREAD)
        self.assertTrue(params["input"][0]["text"].endswith("\n\n" + BODY))
        stored = json.loads(self.queue.status()[0]["evidence"])["delivery"]
        self.assertEqual(stored, {"threadId": THREAD, "submissionId": "queue-id",
                                  "clientUserMessageId": params["clientUserMessageId"]})
        self.assertEqual(await native_send.start_one(self.queue, self.path, self.root, self.id), 0)
        self.assertEqual(sum(method == "thread/queue/add" for method, _ in self.server.calls), 1)
        self.assertFalse(any(method == "turn/start" for method, _ in self.server.calls))

    async def test_uncertain_queue_receipt_is_never_retried(self):
        self.server.active_writer = True
        self.server.mismatched_queue_text = True
        self.assertEqual(await native_send.start_one(self.queue, self.path, self.root, self.id), 1)
        row = self.queue.status()[0]
        self.assertEqual(row["state"], "claimed")
        self.assertTrue(json.loads(row["evidence"])["uncertain"])
        self.assertEqual(await native_send.start_one(self.queue, self.path, self.root, self.id), 0)
        self.assertEqual(sum(method == "thread/queue/add" for method, _ in self.server.calls), 1)

    def test_fallback_is_only_for_native_writer_conflict_on_exact_thread(self):
        params = {"threadId": THREAD}
        error = {"code": -32600, "message": f"thread-store internal error: thread {THREAD} already has a live local writer"}
        self.assertTrue(native_send.writer_already_attached("thread/resume", params, error))
        self.assertFalse(native_send.writer_already_attached("turn/start", params, error))
        self.assertFalse(native_send.writer_already_attached("thread/resume", params, error | {"code": -32603}))
        self.assertFalse(native_send.writer_already_attached("thread/resume", {"threadId": "unrelated"}, error))
        self.assertFalse(native_send.writer_already_attached(
            "thread/resume", params, error | {"message": f"thread {THREAD} is already running with a different rollout path"}))

    def test_queue_receipt_requires_exact_plain_text_and_one_span_field(self):
        delivery = {"client_message_id": "fixture-client", "prompt": BODY}
        result = {"queuedSubmission": {"id": "fixture-submission", "clientUserMessageId": "fixture-client"}}
        item = {"type": "text", "text": BODY}
        for field in ("text_elements", "textElements"):
            with self.subTest(field=field):
                result["queuedSubmission"]["input"] = [item | {field: []}]
                self.assertEqual(native_send.queued_receipt(result, THREAD, delivery),
                                 {"threadId": THREAD, "submissionId": "fixture-submission",
                                  "clientUserMessageId": "fixture-client"})
        for spans in ({"text_elements": [], "textElements": []},
                      {"text_elements": [{"bogus": True}]}, {"text_elements": None}):
            with self.subTest(spans=spans), self.assertRaises(native_send.NativeError):
                result["queuedSubmission"]["input"] = [item | spans]
                native_send.queued_receipt(result, THREAD, delivery)

    async def test_uncertain_start_keeps_claimed_and_never_resends(self):
        self.server.fail_start = True
        self.assertEqual(await native_send.start_one(self.queue, self.path, self.root, self.id), 1)
        self.assertEqual(self.queue.status()[0]["state"], "claimed")
        self.assertEqual(await native_send.start_one(self.queue, self.path, self.root, self.id), 0)
        self.assertEqual(sum(method == "turn/start" for method, _ in self.server.calls), 1)
        rows = self.queue.db.execute("SELECT text FROM outbox WHERE inbox_id=?", (self.id,)).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertIn(f"/close {self.id}", rows[0]["text"])

    async def test_sender_killed_before_receipt_requires_manual_close(self):
        self.history.row_factory = sqlite3.Row
        scope = self.scope[0]
        path = self.root / "thread_history_1.sqlite"

        async def crash(method, params):
            if method != "turn/start":
                return await original(method, params)
            self.server.calls.append((method, params))
            with patch("native_dispatch.os.kill", return_value=None):
                resolve_local(self.queue, self.history, scope)
            self.assertFalse(close_uncertain(self.queue, scope, self.id, path))
            self.assertEqual(self.queue.db.execute("SELECT count(*) FROM outbox WHERE inbox_id=?",
                                                   (self.id,)).fetchone()[0], 0)
            raise SystemExit

        original = self.server.call
        with patch.object(self.server, "call", crash), self.assertRaises(SystemExit):
            await native_send.start_one(self.queue, self.path, self.root, self.id)
        with patch("native_dispatch.os.kill", side_effect=ProcessLookupError):
            for _ in range(2):
                resolve_local(self.queue, self.history, scope)
        self.history.commit()
        self.assertEqual(await native_send.start_one(self.queue, self.path, self.root, self.id), 0)
        self.assertEqual(sum(method == "turn/start" for method, _ in self.server.calls), 1)
        rows = self.queue.db.execute("SELECT text FROM outbox WHERE inbox_id=?", (self.id,)).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertIn(f"/close {self.id}", rows[0]["text"])
        prompt = self.server.calls[-1][1]["input"][0]["text"]
        with self.history:
            self.history.execute("INSERT INTO thread_turns VALUES(?, 't', 11, 'completed', 'u', NULL)", (THREAD,))
            self.history.execute("INSERT INTO thread_items VALUES(?, 't', 'u', 12, 'userMessage', ?)",
                                 (THREAD, json.dumps({"type": "userMessage", "id": "u",
                                                      "content": [{"type": "text", "text": prompt}]})))
        self.assertFalse(close_uncertain(self.queue, scope, self.id, path))
        with self.history:
            self.history.execute("DELETE FROM thread_items")
            self.history.execute("UPDATE thread_turns SET status='inProgress' WHERE turn_id='t'")
        self.assertFalse(close_uncertain(self.queue, scope, self.id, path))
        with self.history:
            self.history.execute("DELETE FROM thread_turns WHERE turn_id='t'")
        with self.queue.db:
            self.assertTrue(close_uncertain(self.queue, scope, self.id, path))
            self.assertFalse(close_uncertain(self.queue, scope, self.id, path))

    async def test_native_approval_stops_and_reports_action_not_executed(self):
        self.server.decision = "item/commandExecution/requestApproval"
        self.assertEqual(await native_send.start_one(self.queue, self.path, self.root, self.id), 0)
        self.assertEqual(self.queue.db.execute("SELECT state FROM inbox WHERE id=?", (self.id,)).fetchone()[0],
                         "answered")
        text = self.queue.db.execute("SELECT text FROM outbox WHERE inbox_id=?", (self.id,)).fetchone()[0]
        self.assertIn("Действие не выполнено.", text)
        self.assertIn("Повторите нужный шаг", text)

    async def test_native_tool_input_stops_and_redirects_to_codex(self):
        self.server.decision = "item/tool/requestUserInput"
        self.assertEqual(await native_send.start_one(self.queue, self.path, self.root, self.id), 0)
        text = self.queue.db.execute("SELECT text FROM outbox WHERE inbox_id=?", (self.id,)).fetchone()[0]
        self.assertIn("понадобился ввод в приложении", text)
        self.assertNotIn("подтверждения", text)

    def test_activation_stales_prior_pending_and_cannot_reset(self):
        activation = json.loads(self.queue.setting(ACTIVATION_KEY))
        self.assertEqual(activation["after_id"], self.legacy)
        with self.assertRaises(ValueError):
            native_send.activate(self.queue)
        self.assertEqual(self.queue.next_pending()["id"], self.id)


if __name__ == "__main__":
    unittest.main()
