import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from native_alerts import CONFIG_NAME, RECOVERY_MS, current_routes, main
from native_queue import NOTIFICATION_TEXT, Queue
from test_support import OWNER_ID, pair_test_bot

ACTIVATION = 1_800_000_000_500
AFTER = ACTIVATION + 1000


class NativeAlertsTests(unittest.TestCase):
    def setUp(self):
        pair_test_bot(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.umask, os.umask(0o077))
        self.root = Path(tmp.name)
        self.queue_path = self.root / "queue"
        self.queue = Queue(self.queue_path)
        self.addCleanup(self.queue.db.close)
        self.state = sqlite3.connect(self.root / "state_5.sqlite")
        self.addCleanup(self.state.close)
        self.state.executescript("""
            CREATE TABLE threads (
                id TEXT PRIMARY KEY, name TEXT, preview TEXT, originator TEXT,
                thread_source TEXT, creator_account_id TEXT, creator_user_id TEXT,
                archived INTEGER, source TEXT, attached_thread_parent_id TEXT,
                agent_path TEXT, agent_nickname TEXT, agent_role TEXT, cwd TEXT,
                project_id TEXT, recency_at_ms INTEGER, first_user_message TEXT
            );
            CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT, position INTEGER);
            CREATE TABLE project_roots (project_id TEXT, path TEXT);
        """)
        self.history = sqlite3.connect(self.root / "thread_history_1.sqlite")
        self.addCleanup(self.history.close)
        self.history.executescript("""
            CREATE TABLE thread_turns (
                thread_id TEXT, turn_id TEXT, rollout_ordinal INTEGER,
                status TEXT, completed_at INTEGER, first_user_item_id TEXT, final_agent_item_id TEXT,
                PRIMARY KEY(thread_id,turn_id)
            );
            CREATE INDEX idx_thread_turns_page ON thread_turns(thread_id,rollout_ordinal);
            CREATE TABLE thread_items (
                thread_id TEXT, turn_id TEXT, item_id TEXT, rollout_ordinal INTEGER,
                created_at_ms INTEGER, item_json TEXT, item_type TEXT,
                PRIMARY KEY(thread_id,turn_id,item_id)
            );
            CREATE INDEX idx_thread_items_by_turn_page ON thread_items(thread_id,turn_id,rollout_ordinal);
            CREATE INDEX idx_thread_items_user_messages ON thread_items(thread_id,rollout_ordinal)
                WHERE item_type='userMessage';
        """)
        self.add_thread("anchor", project_name="Desktop project")
        self.add_thread("legacy", project_name="Legacy project")
        self.seed = [self.route("anchor", title="Desktop chat"), self.route("legacy", title="Legacy chat")]
        self.ordinal = 0

    @staticmethod
    def route(thread_id, host="local", title="Existing route"):
        return {"thread_id": thread_id, "host_id": host, "title": title}

    def add_project(self, project_id, root, title):
        with self.state:
            position = self.state.execute("SELECT count(*) FROM projects").fetchone()[0]
            self.state.execute("INSERT INTO projects VALUES (?,?,?)", (project_id, title, position))
            self.state.execute("INSERT INTO project_roots VALUES (?,?)", (project_id, root))

    def add_thread(self, thread_id, *, project_name=None, in_sidebar=True, **overrides):
        root = f"/projects/{thread_id}"
        if in_sidebar:
            self.add_project(thread_id, root, project_name or thread_id)
        row = {
            "name": None, "preview": "private first prompt", "originator": "Codex Desktop",
            "thread_source": "user", "creator_account_id": "account", "creator_user_id": "user",
            "archived": 0, "source": "vscode", "attached_thread_parent_id": None,
            "agent_path": None, "agent_nickname": None, "agent_role": None, "cwd": root,
            "project_id": None, "recency_at_ms": 0, "first_user_message": "private first prompt",
        }
        row.update(overrides)
        with self.state:
            self.state.execute("INSERT INTO threads VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                               (thread_id, *row.values()))

    def item(self, thread, turn, item_id, kind, *, created_ms=AFTER, **payload):
        self.ordinal += 1
        with self.history:
            self.history.execute("INSERT INTO thread_items VALUES (?,?,?,?,?,?,?)",
                                 (thread, turn, item_id, self.ordinal, created_ms,
                                  json.dumps(payload), kind))

    def turn(self, thread, turn, *, status="completed", at_ms=AFTER, user=True,
             final=True, phase="final_answer", questions=None, text=None, **payload):
        self.ordinal += 1
        has_final = status != "inProgress"
        with self.history:
            self.history.execute("INSERT INTO thread_turns VALUES (?,?,?,?,?,?,?)",
                                 (thread, turn, self.ordinal, status, at_ms // 1000,
                                  "user" if user else None, "final" if has_final else None))
        if user:
            self.item(thread, turn, "user", "userMessage", text="private prompt")
        if has_final and final:
            self.item(thread, turn, "final", "agentMessage", phase=phase,
                      text=text, questions=questions, **payload)

    def decision(self, thread, turn, item_id="question", *, at_ms=AFTER, delivery="async", **overrides):
        self.turn(thread, turn, status="inProgress")
        self.item(thread, turn, item_id, "agentMessage", created_ms=at_ms, delivery=delivery,
                  **({"phase": "final_answer", "questions": [{"id": "legacy"}]} | overrides))

    def run_main(self, *action, at=AFTER, seed=None, expected=0):
        stdout, stderr = io.StringIO(), io.StringIO()
        raw_seed = json.dumps(seed)
        with patch("native_alerts.sys.stdin", io.StringIO(raw_seed)), \
                patch("native_alerts.time.time", return_value=at / 1000), \
                patch("native_alerts.time.time_ns", return_value=at * 1_000_000), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(["--state", str(self.queue_path), "--codex-state", str(self.root), *action])
        self.assertEqual(code, expected, stderr.getvalue())
        return json.loads(stdout.getvalue()) if stdout.getvalue() else None

    def initialize(self, *extra, seed=None, expected=0, anchor="anchor"):
        return self.run_main("initialize", "--anchor-thread-id", anchor, *extra,
                             at=ACTIVATION, seed=self.seed if seed is None else seed, expected=expected)

    def registered_local(self):
        return {
            row["thread_id"]: row["title"] for row in self.queue.db.execute(
                "SELECT * FROM registry WHERE active=1 AND host_id='local'")
        }

    def alerts(self):
        return [
            tuple(row) for row in self.queue.db.execute(
                "SELECT thread_id,turn_id,event_type,item_id FROM notifications ORDER BY rowid")
        ]

    def inbound(self, thread, state, evidence, *, finalized_at_ms=None):
        with self.queue.db:
            row = self.queue.db.execute(
                "INSERT INTO inbox(thread_id,host_id,state,evidence) VALUES (?,?,?,?)",
                (thread, "local", state, json.dumps(evidence)),
            )
            if finalized_at_ms is not None:
                self.queue.db.execute(
                    "INSERT INTO inbox_finalization VALUES (?,?)", (row.lastrowid, finalized_at_ms / 1000)
                )

    def test_activation_and_dry_run_are_private_and_do_not_queue(self):
        self.turn("anchor", "historic", at_ms=ACTIVATION - 1000)
        self.assertEqual(self.initialize("--dry-run"), {"seed": 2, "eligible": 2})
        self.assertFalse((self.queue_path / CONFIG_NAME).exists())
        self.assertEqual(self.initialize(), {"seed": 2, "eligible": 2})
        config = self.queue_path / CONFIG_NAME
        self.assertEqual(config.stat().st_mode & 0o777, 0o600)
        original = config.read_bytes()
        self.initialize(expected=1)
        self.assertEqual(config.read_bytes(), original)
        self.assertEqual(self.run_main("validate"), {
            "seed": 2, "eligible": 2, "active_eligible": 0,
            "completed_candidates": 0, "decision_candidates": 0,
        })
        self.assertEqual(self.registered_local(), {})
        self.assertEqual(self.alerts(), [])

    def test_seed_must_contain_verified_owner_anchor_and_no_ineligible_routes(self):
        self.add_thread("wrong-owner", creator_account_id="different-account")
        self.add_thread("already-archived", archived=1)
        self.initialize(anchor="wrong-owner", expected=1)
        self.initialize(seed=[self.seed[0], self.route("wrong-owner")], expected=1)
        self.initialize(seed=[self.seed[0], self.route("already-archived")], expected=1)
        self.initialize(seed=[self.seed[0], self.route("missing")], expected=1)
        self.initialize(seed=[self.route("anchor", host="durable")], expected=1)
        self.assertFalse((self.queue_path / CONFIG_NAME).exists())

    def test_router_must_be_a_verified_seed_route(self):
        self.add_thread("router")
        self.initialize("--router-thread-id", "router", expected=1)
        self.initialize("--router-thread-id", "", expected=1)
        self.assertFalse((self.queue_path / CONFIG_NAME).exists())
        self.initialize("--router-thread-id", "router", seed=self.seed + [self.route("router")])
        path = self.queue_path / CONFIG_NAME
        config = json.loads(path.read_text())
        self.assertEqual(config["router_thread_id"], "router")
        config["router_thread_id"] = ["router"]
        path.write_text(json.dumps(config))
        self.run_main("poll", expected=1)
        self.assertEqual(self.registered_local(), {})
        self.assertEqual(self.alerts(), [])

    def test_router_survives_catalog_sync_without_proactive_alerts(self):
        self.add_thread("router")
        self.initialize("--router-thread-id", "router", seed=self.seed + [self.route("router")])
        self.turn("router", "fixture-turn")
        self.decision("router", "router-question")
        self.turn("anchor", "manual-task")
        counts = self.run_main("validate")
        self.assertEqual(counts["eligible"], 3)
        self.assertEqual(counts["completed_candidates"], 1)
        self.assertEqual(counts["decision_candidates"], 0)
        self.run_main("poll")
        self.assertIn("router", self.registered_local())
        self.assertEqual(self.alerts(), [("anchor", "manual-task", "completed", "")])
        with self.state:
            self.state.execute("UPDATE threads SET archived=1 WHERE id='router'")
        self.run_main("poll")
        self.assertNotIn("router", self.registered_local())
        with self.state:
            self.state.execute("UPDATE threads SET archived=0 WHERE id='router'")
        self.run_main("poll")
        self.assertIn("router", self.registered_local())
        self.assertEqual(self.alerts(), [("anchor", "manual-task", "completed", "")])

    def test_new_eligible_threads_and_archive_with_existing_routes_and_selection(self):
        self.add_thread("old-route", archived=1)
        self.queue.registry([self.route("old-route"), self.route("anchor"), self.route("cloud", "durable")])
        cloud = self.queue.db.execute("SELECT route FROM registry WHERE host_id='durable'").fetchone()[0]
        old_route = self.queue.db.execute("SELECT route FROM registry WHERE thread_id='old-route'").fetchone()[0]
        with self.queue.db:
            self.queue.set_setting("selected", cloud)
        self.initialize()
        self.add_thread("new", name="Named chat")
        self.add_thread("agent-created", thread_source="agent_created_thread")
        excluded = {
            "wrong-account": {"creator_account_id": "different-account"},
            "wrong-user": {"creator_user_id": "different-user"},
            "unseeded-legacy": {"creator_account_id": None, "creator_user_id": None},
            "partial-owner": {"creator_user_id": None},
            "no-desktop": {"originator": None},
            "cli": {"source": "cli"},
            "subagent": {"thread_source": "subagent"},
            "automation": {"thread_source": "automation"},
            "attached": {"attached_thread_parent_id": "anchor"},
            "invisible": {"preview": ""},
            "archived": {"archived": 1},
        }
        for thread, overrides in excluded.items():
            self.add_thread(thread, **overrides)
            self.turn(thread, "ignore")
        self.turn("old-route", "archived")
        self.turn("legacy", "legacy-turn")
        self.turn("new", "new-turn")
        self.run_main("poll")
        self.assertEqual(self.registered_local(), {
            "anchor": "Desktop project", "legacy": "Legacy project",
            "new": "new · Named chat", "agent-created": "agent-created",
        })
        self.assertEqual(
            self.queue.db.execute("SELECT active FROM registry WHERE route=?", (old_route,)).fetchone()[0], 0
        )
        self.assertEqual(
            self.queue.db.execute("SELECT active FROM registry WHERE route=?", (cloud,)).fetchone()[0], 1
        )
        self.assertEqual(self.queue.setting("selected"), cloud)
        self.assertCountEqual(self.alerts(), [
            ("legacy", "legacy-turn", "completed", ""), ("new", "new-turn", "completed", ""),
        ])

    def test_completion_requires_fresh_matching_final_and_dedupes_across_ticks(self):
        self.initialize()
        self.turn("anchor", "same-second", at_ms=ACTIVATION + 100)
        self.turn("anchor", "future", at_ms=AFTER + 1000)
        self.turn("anchor", "missing-final", final=False)
        self.turn("anchor", "commentary", phase="commentary")
        self.turn("anchor", "question-final", questions=[{"question": "private"}])
        self.turn("anchor", "failed", status="failed")
        self.turn("anchor", "no-user-item", user=False)
        self.turn("anchor", "good")
        self.run_main("poll")
        self.run_main("poll")
        self.assertEqual(self.alerts(), [("anchor", "good", "completed", "")])
        texts = [row[0] for row in self.queue.db.execute("SELECT text FROM outbox")]
        self.assertEqual(texts, ["✅ Desktop project · Готово\n\n" + NOTIFICATION_TEXT["completed"]])

    def test_bounded_recovery_discards_expired_completion(self):
        self.initialize()
        self.turn("anchor", "expired")
        now = AFTER + RECOVERY_MS + 1000
        self.turn("anchor", "fresh", at_ms=now)
        self.run_main("poll", at=now)
        self.assertEqual(self.alerts(), [("anchor", "fresh", "completed", "")])

    def test_many_turns_do_not_hide_a_recent_completion(self):
        self.initialize()
        self.turn("anchor", "recent-completion")
        for index in range(40):
            self.turn("anchor", f"later-failure-{index}", status="failed")
        self.run_main("poll")
        self.assertEqual(self.alerts(), [("anchor", "recent-completion", "completed", "")])

    def test_recovered_alerts_expire_from_original_event_time(self):
        self.initialize()
        self.turn("anchor", "recent-completion")
        decision_at = AFTER + 1250
        self.decision("legacy", "recent-decision", at_ms=decision_at)
        self.run_main("poll", at=decision_at + 3000)
        alerts = dict(self.queue.db.execute("""
            SELECT o.thread_id,e.expires_at FROM outbox AS o
            JOIN outbox_notification_expiry AS e ON e.outbox_id=o.id
        """).fetchall())
        self.assertEqual(alerts, {
            "anchor": AFTER // 1000 + RECOVERY_MS / 1000,
            "legacy": (decision_at + RECOVERY_MS) / 1000,
        })

    def test_decision_requires_pending_structured_question_and_has_per_item_dedupe(self):
        self.initialize()
        self.add_thread("resolved")
        self.add_thread("unsupported")
        self.decision("resolved", "resolved-turn")
        self.item("resolved", "resolved-turn", "later-user", "userMessage")
        self.decision("unsupported", "sync-tool", delivery="sync")
        self.decision("unsupported", "old-question", at_ms=ACTIVATION)
        self.decision("unsupported", "missing-structure", questions=None)
        self.decision("anchor", "pending")
        self.assertEqual(self.run_main("validate")["decision_candidates"], 1)
        self.run_main("poll")
        self.run_main("poll")
        self.assertEqual(self.alerts(), [("anchor", "pending", "decision", "question")])
        self.item("anchor", "pending", "question-2", "agentMessage",
                  delivery="async", phase="final_answer", questions=[{"id": "legacy"}])
        self.run_main("poll")
        self.assertEqual(self.alerts(), [
            ("anchor", "pending", "decision", "question"),
            ("anchor", "pending", "decision", "question-2"),
        ])
        texts = [row[0] for row in self.queue.db.execute("SELECT text FROM outbox")]
        self.assertEqual(texts, ["❓ Desktop project · Нужен ответ\n\n" + NOTIFICATION_TEXT["decision"]] * 2)

    def test_telegram_turns_and_uncertain_routes_do_not_duplicate_responses(self):
        self.initialize()
        for thread in ("claimed", "delivered", "ambiguous", "old-ambiguous", "closed"):
            self.add_thread(thread)
        old = AFTER - RECOVERY_MS - 1000
        self.inbound("anchor", "answered", {"replies": {"final": {"turn_id": "telegram"}}},
                     finalized_at_ms=old)
        self.inbound("claimed", "claimed", {"baseline": {}})
        self.inbound("delivered", "delivered", {"delivery": {"turnId": "different-turn"}})
        self.inbound("ambiguous", "answered", {"replies": {"unknown": {}}}, finalized_at_ms=AFTER)
        self.inbound("old-ambiguous", "answered", {"replies": {"unknown": {}}}, finalized_at_ms=old)
        self.inbound("closed", "closed", {"prior": {"delivery": {"turn_id": "closed-turn"}}})
        for thread, turn in [
            ("anchor", "telegram"), ("anchor", "local-task"), ("claimed", "claimed-turn"),
            ("delivered", "delivered-turn"), ("ambiguous", "ambiguous-turn"), ("closed", "closed-turn"),
            ("old-ambiguous", "unrelated-local-task"),
        ]:
            self.turn(thread, turn)
        self.run_main("poll")
        self.assertCountEqual(self.alerts(), [
            ("anchor", "local-task", "completed", ""),
            ("old-ambiguous", "unrelated-local-task", "completed", ""),
        ])

    def test_unknown_history_schema_does_not_change_registry_or_queue(self):
        self.queue.registry([self.route("anchor")])
        self.initialize()
        with self.history:
            self.history.execute("DROP TABLE thread_items")
        self.run_main("poll", expected=1)
        self.assertEqual(self.registered_local(), {"anchor": "Existing route"})
        self.assertEqual(self.alerts(), [])

    def test_verified_all_archived_deactivates_local_catalog(self):
        self.queue.registry([self.route("anchor"), self.route("legacy"), self.route("remote", "durable")])
        anchor = self.queue.db.execute("SELECT route FROM registry WHERE thread_id='anchor'").fetchone()[0]
        with self.queue.db:
            self.queue.set_setting("selected", anchor)
        self.initialize()
        with self.state:
            self.state.execute("UPDATE threads SET archived=1")
        self.run_main("poll")
        self.assertEqual(self.registered_local(), {})
        self.assertEqual(self.queue.db.execute("SELECT active FROM registry WHERE route=?", (anchor,)).fetchone()[0], 0)
        self.assertEqual(self.queue.db.execute("SELECT active FROM registry WHERE thread_id='remote'").fetchone()[0], 1)
        self.assertEqual(self.queue.setting("selected"), anchor)
        self.assertEqual(self.alerts(), [])

    def test_empty_catalog_deactivates_previous_routes(self):
        self.queue.registry([self.route("anchor")])
        self.initialize()
        with self.state:
            self.state.execute("DELETE FROM projects")
        self.turn("anchor", "no-longer-in-sidebar")
        self.assertEqual(current_routes(self.queue_path, self.root), {})
        self.run_main("poll")
        self.assertEqual(self.registered_local(), {})
        self.assertEqual(self.alerts(), [])

    def test_unknown_sidebar_schema_never_exposes_a_broad_fallback(self):
        self.queue.registry([self.route("anchor")])
        self.initialize()
        with self.state:
            self.state.execute("DROP TABLE project_roots")
        self.turn("anchor", "unknown-project")
        with self.assertRaises(sqlite3.Error):
            current_routes(self.queue_path, self.root)
        self.run_main("poll", expected=1)
        self.assertEqual(self.alerts(), [])

    def test_scope_excludes_no_project_nested_other_owner_and_conflicting_membership(self):
        self.initialize()
        self.add_thread("standalone", in_sidebar=False)
        self.add_thread("nested", in_sidebar=False, cwd="/projects/anchor/subfolder")
        self.add_thread("other-account", in_sidebar=False, cwd="/projects/anchor",
                        creator_account_id="different")
        self.add_thread("unknown-owner", in_sidebar=False, cwd="/projects/anchor", creator_user_id=None)
        self.add_thread("wrong-project", in_sidebar=False, cwd="/projects/anchor", project_id="legacy")
        self.add_thread("same-project", in_sidebar=False, cwd="/projects/anchor", project_id="anchor")
        self.add_thread("other-visible", project_name="New sidebar project")
        self.queue.registry([self.route("standalone"), self.route("anchor", title="Чат Codex")])
        old_id = self.queue.db.execute("SELECT route FROM registry WHERE thread_id='anchor'").fetchone()[0]
        for thread in ("standalone", "nested", "other-account", "unknown-owner", "wrong-project",
                       "same-project", "other-visible", "anchor"):
            self.turn(thread, "result", text="Изменение проверено.")
        self.run_main("poll")
        self.assertEqual(current_routes(self.queue_path, self.root), self.registered_local())
        self.assertEqual(set(self.registered_local()), {"anchor", "legacy", "same-project", "other-visible"})
        self.assertCountEqual(self.alerts(), [
            (thread, "result", "completed", "") for thread in ("anchor", "same-project", "other-visible")
        ])
        anchor = self.queue.db.execute("SELECT route,title FROM registry WHERE thread_id='anchor'").fetchone()
        self.assertEqual(tuple(anchor), (old_id, "Desktop project"))
        with self.state:
            self.state.execute("UPDATE projects SET name='Renamed project' WHERE id='anchor'")
        self.run_main("poll")
        anchor = self.queue.db.execute("SELECT route,title FROM registry WHERE thread_id='anchor'").fetchone()
        self.assertEqual(tuple(anchor), (old_id, "Renamed project"))

    def test_rich_content_comes_only_from_verified_final_or_pending_questions(self):
        self.initialize()
        with self.state:
            self.state.execute("UPDATE threads SET name=first_user_message WHERE id='anchor'")
        self.turn("anchor", "old", at_ms=ACTIVATION - 1000, text="OLD RESULT")
        self.turn("anchor", "hidden", text="HIDDEN RESULT", visibility="internal")
        self.turn("anchor", "completed", text="Проверки прошли. [Изменения](https://github.com/org/repo/pull/12)")
        self.item("anchor", "completed", "tools", "commandExecution", text="PRIVATE TOOL RESULT")
        self.decision(
            "legacy", "pending", text="UNVERIFIED DECISION PREAMBLE",
            questions=[{"title": "Запустить сборку?", "options": ["Да", "Позже"],
                        "metadata": "PRIVATE OPTION METADATA"}],
        )
        self.add_thread("secret-questions")
        self.add_thread("private-options")
        self.decision("secret-questions", "secret", questions=[{"question": "PRIVATE QUESTION", "isSecret": True}])
        self.decision("private-options", "private-option", questions=[{"title": "PRIVATE PENDING TEXT", "options": [
            {"label": "PRIVATE OPTION", "metadata": {"is_internal": True}},
        ]}])
        for flag in ("is_hidden", "is_subagent", "secret", "is_secret", "internal", "isInternal", "approval"):
            self.turn("anchor", "protected-" + flag, text="PRIVATE FLAGGED RESULT", **{flag: True})
        self.run_main("poll")
        self.run_main("poll")
        rows = self.queue.db.execute("SELECT chat_id,text FROM outbox ORDER BY id").fetchall()
        self.assertEqual([row["chat_id"] for row in rows], [OWNER_ID] * 2)
        texts = "\n".join(row["text"] for row in rows)
        self.assertIn("✅ Desktop project · Готово", texts)
        self.assertIn("Проверки прошли. Изменения — https://github.com/org/repo/pull/12", texts)
        self.assertIn("❓ Legacy project · Нужен ответ\n\nЗапустить сборку?\n• Да\n• Позже", texts)
        for private in ("OLD RESULT", "HIDDEN RESULT", "PRIVATE", "PREAMBLE", "private first prompt"):
            self.assertNotIn(private, texts)

    def test_public_config_fails_closed(self):
        self.initialize()
        (self.queue_path / CONFIG_NAME).chmod(0o644)
        self.turn("anchor", "would-otherwise-qualify")
        self.run_main("poll", expected=1)
        self.assertEqual(self.registered_local(), {})
        self.assertEqual(self.alerts(), [])


if __name__ == "__main__":
    unittest.main()
