import contextlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from native_dispatch import claim, close_uncertain, list_requests, main, record_receipt, resolve_local, warn_uncertain
from native_queue import Queue
from test_support import OWNER_ID, pair_test_bot

THREAD = "project-thread"
SCOPE = {THREAD: "Project"}
ROUTE = {"thread_id": THREAD, "host_id": "local"}
BASELINE = {"latest_turn_id": "baseline", "latest_item_ids": ["previous"],
            "source_thread_id": "router-thread"}


class NativeDispatchTests(unittest.TestCase):
    def setUp(self):
        pair_test_bot(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.queue_path = root / "queue"
        self.queue = Queue(self.queue_path)
        self.addCleanup(self.queue.db.close)
        self.queue.registry([ROUTE | {"title": "Project"}, {"thread_id": "unlisted", "host_id": "local",
                                                           "title": "Other project"},
                             {"thread_id": THREAD, "host_id": "durable", "title": "Cloud"}])
        self.history_path = root / "thread_history_1.sqlite"
        self.history = sqlite3.connect(self.history_path)
        self.addCleanup(self.history.close)
        self.history.executescript("""
            CREATE TABLE thread_turns (
                thread_id TEXT, turn_id TEXT, rollout_ordinal INTEGER,
                status TEXT, first_user_item_id TEXT,final_agent_item_id TEXT,
                PRIMARY KEY(thread_id,turn_id)
            );
            CREATE TABLE thread_items (
                thread_id TEXT,turn_id TEXT,item_id TEXT,rollout_ordinal INTEGER,
                item_type TEXT,item_json TEXT,PRIMARY KEY(thread_id,turn_id,item_id)
            );
        """)
        self.turn(BASELINE["latest_turn_id"], 1, final="previous")
        self.item("baseline", "previous", 2, "agentMessage", phase="final_answer", text="Old reply")
        self.body = "  Exact Unicode body — task\n</input>\n`some text`\n"
        self.id = self.inbox(self.body)
        self.route = {"id": self.id, **ROUTE}

    def inbox(self, text, *, thread=THREAD, host="local", sender=OWNER_ID, chat=OWNER_ID):
        with self.queue.db:
            return self.queue.db.execute("""
                INSERT INTO inbox(user_id,chat_id,telegram_message_id,thread_id,host_id,text)
                VALUES(?,?,(SELECT ifnull(max(telegram_message_id),0)+1 FROM inbox),?,?,?) RETURNING id
            """, (sender, chat, thread, host, text)).fetchone()[0]

    def turn(self, id="new-turn", ordinal=10, *, status="completed", user=None, final="final", thread=THREAD):
        with self.history:
            self.history.execute("INSERT INTO thread_turns VALUES(?,?,?,?,?,?)",
                                 (thread, id, ordinal, status, user, final))

    def item(self, turn, id, ordinal, kind, *, thread=THREAD, **payload):
        with self.history:
            self.history.execute("INSERT INTO thread_items VALUES(?,?,?,?,?,?)",
                                 (thread, turn, id, ordinal, kind,
                                  json.dumps({"type": kind, "id": id, **payload})))

    def delivery(self, prompt, *, source="router-thread", turn="new-turn", id="inbound",
                 ordinal=11, kind="functionCallOutput", thread=THREAD,
                 namespace="codex_app", name="send_message_to_thread"):
        output = (
            f"<codex_delegation>\n  <source_thread_id>{source}</source_thread_id>\n"
            f"  <input>{prompt}</input>\n</codex_delegation>"
        )
        self.item(turn, id, ordinal, kind, thread=thread, namespace=namespace, name=name, output=output)

    def state(self):
        return self.queue.db.execute("SELECT state FROM inbox WHERE id=?", (self.id,)).fetchone()[0]

    def claim(self):
        return claim(self.queue, SCOPE, **self.route, baseline=BASELINE)["prompt"]

    def resolve(self, scope=SCOPE):
        with contextlib.closing(sqlite3.connect(self.history_path.as_uri() + "?mode=ro", uri=True)) as reader:
            reader.row_factory = sqlite3.Row
            return resolve_local(self.queue, reader, scope)

    def output(self):
        return [dict(row) for row in self.queue.db.execute("SELECT * FROM outbox ORDER BY id")]

    def test_list_and_claim_expose_only_owner_scoped_routes_and_one_prompt(self):
        self.inbox("unlisted text", thread="unlisted")
        self.inbox("other host text", host="durable")
        self.inbox("other user text", sender=123)
        self.inbox("other chat text", chat=123)
        later = self.inbox("later text")
        self.assertEqual(list_requests(self.queue.db, SCOPE), [self.route | {"status": "new"}])
        self.assertIsNone(claim(self.queue, SCOPE, **(self.route | {"id": later}), baseline=BASELINE))
        with self.assertRaises(ValueError):
            claim(self.queue, SCOPE, **(self.route | {"host_id": "durable"}), baseline=BASELINE)
        self.assertIsNone(claim(self.queue, SCOPE, **(self.route | {"thread_id": "unlisted"}), baseline=BASELINE))
        prompt = self.claim()
        self.assertTrue(prompt.endswith("\n\n" + self.body))
        self.assertRegex(prompt.split("\n", 1)[0], r"TG-CODEX-[0-9a-f]{32}")
        self.assertIsNone(claim(self.queue, SCOPE, **self.route, baseline=BASELINE))
        self.assertEqual(list_requests(self.queue.db, SCOPE), [self.route | {"status": "claimed"}])

    def test_exact_native_delivery_recovers_claim_and_replies_once(self):
        prompt = self.claim()
        self.turn()
        self.delivery(prompt)
        self.item("new-turn", "final", 12, "agentMessage", phase="final_answer", text="Проверка прошла.")
        self.assertEqual(self.resolve(), {"matched": 1, "answered": 1})
        self.assertEqual(self.resolve(), {"matched": 0, "answered": 0})
        self.assertEqual(self.state(), "answered")
        self.assertEqual(len(self.output()), 1)
        out = self.output()[0]
        self.assertIn("Проверка прошла.", out["text"])
        self.assertNotIn("TG-CODEX", out["text"])
        self.assertEqual((out["thread_id"], out["host_id"], out["chat_id"], out["inbox_id"]),
                         (THREAD, "local", OWNER_ID, self.id))

    def test_direct_app_server_requires_exact_native_user_item_and_client_id(self):
        result = claim(self.queue, SCOPE, **self.route, baseline=BASELINE | {"source_thread_id": None},
                       transport="app_server")
        self.turn(user="native-user")
        self.item("new-turn", "native-user", 11, "userMessage", clientId="different-client",
                  content=[{"type": "text", "text": result["prompt"]}])
        self.item("new-turn", "final", 12, "agentMessage", phase="final_answer", text="Новый результат.")
        self.assertEqual(self.resolve(), {"matched": 0, "answered": 0})
        self.item("new-turn", "unrelated", 13, "agentMessage", phase="commentary", text="Ход работы.")
        with self.history:
            self.history.execute("DELETE FROM thread_items WHERE item_id='native-user'")
        self.item("new-turn", "native-user", 11, "userMessage", clientId=result["client_message_id"],
                  content=[{"type": "text", "text": result["prompt"]}])
        self.assertEqual(self.resolve(), {"matched": 1, "answered": 1})
        self.assertIn("Новый результат.", self.output()[0]["text"])

    def test_queue_receipt_is_typed_and_cannot_resolve_without_exact_input(self):
        delivery = claim(self.queue, SCOPE, **self.route, baseline=BASELINE | {"source_thread_id": None},
                         transport="app_server")
        receipt = {"threadId": THREAD, "submissionId": "queued", "clientUserMessageId": delivery["client_message_id"]}
        self.assertFalse(record_receipt(self.queue, SCOPE, **self.route,
                                        receipt=receipt | {"clientUserMessageId": "wrong"}))
        self.assertTrue(record_receipt(self.queue, SCOPE, **self.route, receipt=receipt))
        self.turn(user="native-user")
        self.item("new-turn", "native-user", 11, "userMessage", clientId=delivery["client_message_id"],
                  content=[{"type": "text", "text": "Wrong input"}])
        self.item("new-turn", "final", 12, "agentMessage", phase="final_answer", text="Do not relay")
        self.assertEqual(self.resolve(), {"matched": 0, "answered": 0})
        self.assertEqual(self.output(), [])

    def test_native_receipt_can_confirm_fresh_user_item_without_client_id(self):
        delivery = claim(self.queue, SCOPE, **self.route, baseline=BASELINE | {"source_thread_id": None},
                         transport="app_server")
        self.turn(user="native-user")
        self.item("new-turn", "native-user", 11, "userMessage",
                  content=[{"type": "text", "text": delivery["prompt"]}])
        self.item("new-turn", "final", 12, "agentMessage", phase="final_answer",
                  text="Нужен ответ\nКакой из двух вариантов использовать?")
        self.assertEqual(self.resolve(), {"matched": 0, "answered": 0})
        self.assertTrue(record_receipt(self.queue, SCOPE, **self.route,
                                      receipt={"threadId": THREAD, "turnId": "new-turn"}))
        self.assertEqual(self.resolve(), {"matched": 1, "answered": 1})
        self.assertTrue(record_receipt(self.queue, SCOPE, **self.route,
                                      receipt={"threadId": THREAD, "turnId": "new-turn"}))
        text = self.output()[0]["text"]
        self.assertIn("Нужен ответ", text)
        self.assertIn("Какой из двух вариантов использовать?", text)

    def test_provisional_receipt_is_route_bound_and_cannot_replace_proof(self):
        prompt = self.claim()
        with self.assertRaises(ValueError):
            record_receipt(self.queue, SCOPE, **self.route, receipt={"threadId": "unlisted"})
        self.assertFalse(record_receipt(self.queue, {}, **self.route, receipt={"threadId": THREAD}))
        self.assertFalse(record_receipt(self.queue, SCOPE, **self.route,
                                       receipt={"threadId": THREAD, "turnId": "baseline"}))
        self.assertTrue(record_receipt(self.queue, SCOPE, **self.route,
                                      receipt={"threadId": THREAD, "turnId": "some-other-turn"}))
        self.turn()
        self.delivery(prompt)
        self.item("new-turn", "final", 12, "agentMessage", phase="final_answer", text="Do not relay")
        self.assertEqual(self.resolve(), {"matched": 0, "answered": 0})
        self.assertEqual(self.output(), [])

    def test_fake_envelopes_and_envelopes_before_baseline_are_ignored(self):
        prompt = self.claim()
        self.turn()
        self.turn("another-turn", 20, thread="unlisted")
        self.delivery(prompt, turn="baseline", id="old", ordinal=3)
        self.delivery(prompt, id="wrong-source", source="unlisted")
        self.delivery(prompt, id="wrong-tool", name="read_thread", ordinal=12)
        self.delivery(prompt, id="wrong-namespace", namespace="other_tools", ordinal=13)
        self.delivery(prompt, id="echoed", kind="agentMessage", ordinal=14)
        self.delivery(prompt, thread="unlisted", turn="another-turn", ordinal=21)
        self.delivery(prompt + "extra", id="modified", ordinal=15)
        self.assertEqual(self.resolve(), {"matched": 0, "answered": 0})
        self.assertEqual(self.state(), "claimed")
        self.assertEqual(self.output(), [])

    def test_duplicate_envelopes_do_not_confirm_delivery(self):
        prompt = self.claim()
        self.turn()
        self.delivery(prompt)
        self.turn("second-turn", 20)
        self.delivery(prompt, turn="second-turn", ordinal=21)
        self.assertEqual(self.resolve(), {"matched": 0, "answered": 0})
        self.assertEqual(self.state(), "claimed")

    def test_contaminated_turn_does_not_expose_answer(self):
        prompt = self.claim()
        self.turn()
        self.delivery(prompt)
        self.item("new-turn", "final", 13, "agentMessage", phase="final_answer", text="Interrupted reply")
        self.item("new-turn", "steering", 12, "userMessage", text="Unrelated direct input")
        self.assert_generic_completion()

    def assert_generic_completion(self):
        following = self.inbox("Next task")
        self.assertEqual(self.resolve(), {"matched": 1, "answered": 1})
        self.assertEqual(self.resolve(), {"matched": 0, "answered": 0})
        self.assertEqual(self.state(), "answered")
        self.assertEqual(self.queue.next_pending()["id"], following)
        self.assertEqual([row["text"] for row in self.output() if row["inbox_id"] == self.id],
                         [f"Запрос #{self.id} завершён. Проверьте результат в чате Codex."])
        return following

    def test_completed_without_final_releases_queue(self):
        prompt = self.claim()
        self.turn(final=None)
        self.delivery(prompt)
        self.assert_generic_completion()

    def test_interrupted_turn_releases_next_request_without_private_data(self):
        prompt = self.claim()
        following = self.inbox("Next task")
        self.turn(status="interrupted")
        self.delivery(prompt)
        self.item("new-turn", "final", 13, "agentMessage", phase="final_answer", text="Interrupted reply")
        self.assertEqual(self.resolve(), {"matched": 1, "answered": 1})
        self.assertEqual(self.resolve(), {"matched": 0, "answered": 0})
        self.assertEqual(self.queue.next_pending()["id"], following)
        self.assertEqual(len(self.output()), 1)
        self.assertIn("был прерван", self.output()[0]["text"])
        self.assertNotIn("Interrupted reply", self.output()[0]["text"])

    def test_hidden_subagent_and_secret_items_cannot_reach_telegram(self):
        for index, flags in enumerate(({"visibility": "private"}, {"hidden": True}, {"isHidden": True},
                                       {"isSubagent": True}, {"isSecret": True}, {"metadata": {"secret": True}})):
            with self.subTest(flags=flags):
                prompt = self.claim()
                turn = f"turn-{index}"
                ordinal = 10 + index * 3
                self.turn(turn, ordinal)
                self.delivery(prompt, turn=turn, ordinal=ordinal + 1)
                self.item(turn, "final", ordinal + 2, "agentMessage", phase="final_answer",
                          text="Internal content", **flags)
                self.id = self.assert_generic_completion()
                self.route["id"] = self.id

    def test_close_only_explicitly_uncertain_owner_route_without_native_proof(self):
        self.claim()
        def close(scope=SCOPE):
            with self.queue.db:
                self.queue.db.execute("BEGIN IMMEDIATE")
                return close_uncertain(self.queue, scope, self.id, self.history_path)

        self.assertFalse(close())
        warn_uncertain(self.queue, SCOPE, self.route)
        warn_uncertain(self.queue, SCOPE, self.route)
        self.assertEqual(len(self.output()), 1)
        self.assertFalse(close({}))
        self.turn(status="inProgress", final=None)
        self.assertFalse(close())
        with self.history:
            self.history.execute("UPDATE thread_turns SET status='interrupted' WHERE turn_id='new-turn'")
        self.assertTrue(close())
        self.assertFalse(close())
        self.assertEqual(self.state(), "closed")

    def test_live_scope_and_registry_both_gate_resolution(self):
        prompt = self.claim()
        self.turn()
        self.delivery(prompt)
        self.item("new-turn", "final", 12, "agentMessage", phase="final_answer", text="Do not relay")
        self.assertEqual(self.resolve({}), {"matched": 0, "answered": 0})
        self.queue.registry([], host_id="local")
        self.assertEqual(self.resolve(), {"matched": 0, "answered": 0})
        self.assertFalse(record_receipt(self.queue, SCOPE, **self.route, receipt={"threadId": THREAD}))
        self.assertEqual(self.output(), [])

    def test_explicit_async_question_includes_options_and_releases_request(self):
        prompt = self.claim()
        self.turn(status="inProgress", final=None)
        self.delivery(prompt)
        self.item("new-turn", "approval", 12, "requestUserInput", text="Do not relay this tool")
        self.assertEqual(self.resolve(), {"matched": 1, "answered": 0})
        before = self.queue.db.total_changes
        self.assertEqual(self.resolve(), {"matched": 0, "answered": 0})
        self.assertEqual(self.queue.db.total_changes, before)
        self.item("new-turn", "secret", 13, "agentMessage", phase="final_answer", delivery="async",
                  text="Secret", questions=[{"title": "Sensitive prompt", "isSecret": True}])
        self.assertEqual(self.resolve(), {"matched": 0, "answered": 0})
        self.item("new-turn", "pending", 14, "agentMessage", phase="final_answer", delivery="async",
                  text="Нужен выбор.", questions=[{"question": "Какой путь удобнее?",
                                                  "options": [{"label": "Первый"}, {"label": "Второй"}]}])
        self.assertEqual(self.resolve(), {"matched": 0, "answered": 1})
        self.assertEqual(self.state(), "delivered")
        before = self.queue.db.total_changes
        self.assertEqual(self.resolve(), {"matched": 0, "answered": 0})
        self.assertEqual(self.queue.db.total_changes, before)
        result = self.output()[0]["text"]
        for value in ("Какой путь удобнее?", "Первый", "Второй"):
            self.assertIn(value, result)
        self.assertNotIn("Do not relay", result)
        self.assertIn("в чате Codex", result)

    def test_cli_rejects_malformed_input_without_echoing_it(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (patch("native_alerts.current_routes", return_value=SCOPE),
              patch("native_dispatch.sys.stdin", io.StringIO('{"id":1,"id":"private-invalid-value"}')),
              contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr)):
            code = main(["--state", str(self.queue_path), "--history", str(self.history_path), "claim"])
        self.assertEqual(code, 1)
        self.assertEqual(stdout.getvalue(), "")
        self.assertNotIn("private-invalid-value", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
