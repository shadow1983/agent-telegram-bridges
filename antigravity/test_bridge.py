"""Unit tests for the pure-stdlib Antigravity Telegram bridge."""

from contextlib import contextmanager
import http.server
import inspect
import io
import json
import os
import sqlite3
import stat
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from antigravity_client import AntigravityClient, AntigravityError
from bridge import (
    ACTIVE_GETUPDATES_TIMEOUT_SECONDS,
    BOT_COMMANDS,
    CONVERSATION_CACHE_TTL_SECONDS,
    IDLE_GETUPDATES_TIMEOUT_SECONDS,
    MAX_CONSECUTIVE_LS_ERRORS,
    PROACTIVE_IDLE_SETTLE_SECONDS,
    PROACTIVE_POLL_INTERVAL_ACTIVE_SECONDS,
    PROACTIVE_POLL_INTERVAL_IDLE_SECONDS,
    STATUS_LABELS,
    Bridge,
    ParentDeathWatcher,
    acquire_lock_with_retry,
    configure_menu,
    main,
    owner_private,
)
from store import Store
from telegram_content import NOTIFICATION_LIMIT, REPLY_LIMIT
from telegram_files import FileError
from telegram_transport import (
    ALLOWED_METHODS,
    KEYCHAIN_SERVICE,
    Telegram,
    TelegramConflict,
    TelegramError,
    read_token,
)

BOT_ID = 999
OWNER_ID = 424242
BOT_USERNAME = "FixtureBridgeBot"
FAKE_TOKEN = "123456:fake-test-token"
OWNER = {"id": OWNER_ID, "is_bot": False}
PRIVATE = {"id": OWNER_ID, "type": "private"}
DOCUMENT = {"file_id": "sample_document", "file_name": "sample.txt"}


def setUpModule():
    for name, value in (
        ("telegram_transport.OWNER_ID", OWNER_ID),
        ("telegram_transport.BOT_USERNAME", BOT_USERNAME),
        ("bridge.OWNER_ID", OWNER_ID),
        ("bridge.BOT_USERNAME", BOT_USERNAME),
    ):
        override = mock.patch(name, value)
        override.start()
        unittest.addModuleCleanup(override.stop)


class FakeTelegram:
    """In-memory Telegram transport stub for Bridge unit tests."""

    def __init__(self, token=FAKE_TOKEN):
        self._token = token
        self.calls = []
        self.updates = []
        self.fail_method = None
        self.sent = []

    def redact(self, text):
        if not self._token or not isinstance(text, str):
            return text
        return text.replace(self._token, "[redacted]")

    def request(self, method, **params):
        self.calls.append((method, params))
        if method == self.fail_method:
            raise TelegramError(method)
        if method == "getUpdates":
            batch = list(self.updates)
            self.updates.clear()
            return batch
        if method == "sendMessage":
            msg_id = len(self.sent) + 100
            self.sent.append(params)
            return {"chat": PRIVATE, "message_id": msg_id}
        if method in ("answerCallbackQuery", "setMyCommands", "setChatMenuButton"):
            return True
        raise AssertionError(f"Unexpected method: {method}")


class FakeAntigravityClient(AntigravityClient):
    """Fake AntigravityClient backed by in-memory conversations and real temp brain/projects dirs."""

    def __init__(self, projects_dir, brain_dir):
        super().__init__(
            ls_address="127.0.0.1:1",
            csrf_token="fake-csrf",
            projects_dir=projects_dir,
            brain_dir=brain_dir,
        )
        self.conversations = {}
        self.sent_calls = []
        self.list_calls = []
        self.fail_send = None
        self.fail_send_uncertain = False
        self.created_calls = []
        self.fail_get = False

    def list_conversations(self, project_id=None, max_items=100):
        self.list_calls.append((project_id, max_items))
        if self.fail_get:
            raise AntigravityError("LS offline")
        _, names, sidecar_ids = self._scan_projects()
        items = []
        for conv in self.conversations.values():
            pid = conv.get("project_id", "")
            if pid in sidecar_ids:
                continue
            parent_id = conv.get("parent_conversation_id", "")
            if isinstance(parent_id, str) and parent_id.strip():
                continue
            if project_id and pid != project_id:
                continue
            item = dict(conv)
            item["project_name"] = names.get(pid, "No project") if pid else "No project"
            items.append(item)
        return items[:max_items]

    def get_conversation(self, conversation_id):
        if self.fail_get:
            raise AntigravityError("LS offline")
        conv = self.conversations.get(conversation_id)
        if conv is None:
            raise AntigravityError("Conversation not found", status_code=404, not_found=True)
        _, names, _ = self._scan_projects()
        item = dict(conv)
        pid = item.get("project_id", "")
        item["project_name"] = names.get(pid, "No project") if pid else "No project"
        return item

    def create_conversation(self, project_id, title=None, model=None):
        self.created_calls.append({"project_id": project_id, "title": title, "model": model})
        _, names, _ = self._scan_projects()
        conv_id = f"conv-created-{len(self.created_calls)}"
        conv = {
            "conversation_id": conv_id,
            "project_id": project_id,
            "project_name": names.get(project_id, "No project"),
            "title": title or "Antigravity chat",
            "run_state": "RUN_STATE_IDLE",
            "update_time": "2026-12-06T12:00:00Z",
        }
        self.conversations[conv_id] = conv
        return dict(conv)

    def send_message_as_user(self, conversation_id, text):
        self.sent_calls.append((conversation_id, text))
        if self.fail_send:
            raise AntigravityError(self.fail_send, uncertain=self.fail_send_uncertain)
        return {"conversationId": conversation_id, "status": "ok"}


def write_project_json(projects_dir, proj_id, name, folders=None, sidecar=False):
    payload = {
        "id": proj_id,
        "name": name,
        "projectResources": {"resources": folders or []},
    }
    if sidecar:
        payload["sidecar"] = True
    (projects_dir / f"{proj_id}.json").write_text(json.dumps(payload), encoding="utf-8")


def write_transcript(brain_dir, conv_id, steps, full_steps=None):
    logs_dir = brain_dir / conv_id / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    with (logs_dir / "transcript.jsonl").open("w", encoding="utf-8") as handle:
        for item in steps:
            if isinstance(item, str):
                handle.write(item + "\n")
            else:
                handle.write(json.dumps(item, ensure_ascii=False) + "\n")
    if full_steps is not None:
        with (logs_dir / "transcript_full.jsonl").open("w", encoding="utf-8") as handle:
            for item in full_steps:
                handle.write(json.dumps(item, ensure_ascii=False) + "\n")


class TransportTests(unittest.TestCase):
    def test_redact_and_errors_never_leak_token(self):
        tg = Telegram(FAKE_TOKEN, extra_secrets=("csrf-secret-xyz",))
        self.assertEqual(tg.redact(f"url=https://api.telegram.org/bot{FAKE_TOKEN}/getMe"), "url=https://api.telegram.org/bot[redacted]/getMe")
        self.assertEqual(tg.redact("csrf=csrf-secret-xyz"), "csrf=[redacted]")
        self.assertEqual(
            Telegram(FAKE_TOKEN).redact("token+csrf", extra_secrets=("csrf",)),
            "token+[redacted]",
        )
        self.assertEqual(Telegram("").redact("abc"), "abc")

        for non_dict_json in ("[]", '"hello"', "null"):
            fake_resp = mock.MagicMock()
            fake_resp.__enter__.return_value = io.StringIO(non_dict_json)
            with mock.patch("telegram_transport.urllib.request.urlopen", return_value=fake_resp):
                with self.assertRaises(TelegramError):
                    tg.request("getMe")

        with mock.patch("telegram_transport.urllib.request.urlopen") as m_open:
            import urllib.error

            m_open.side_effect = urllib.error.HTTPError(
                f"https://api.telegram.org/bot{FAKE_TOKEN}/getUpdates",
                409,
                "Conflict",
                {},
                None,
            )
            with self.assertRaises(TelegramConflict) as ctx:
                tg.request("getUpdates", offset=0)
            self.assertNotIn(FAKE_TOKEN, str(ctx.exception))

        with mock.patch("telegram_transport.urllib.request.urlopen") as m_open:
            m_open.side_effect = OSError(f"boom {FAKE_TOKEN}")
            with self.assertRaises(TelegramError) as ctx:
                tg.request("getMe")
            self.assertNotIn(FAKE_TOKEN, str(ctx.exception))

    def test_unpaired_source_never_reads_keychain(self):
        with (
            mock.patch("telegram_transport.OWNER_ID", 0),
            mock.patch("telegram_transport.BOT_USERNAME", ""),
            mock.patch("telegram_transport.subprocess.run") as run,
        ):
            with self.assertRaisesRegex(RuntimeError, "unconfigured"):
                read_token()
        run.assert_not_called()

    def test_read_token_validation(self):
        good = mock.Mock(returncode=0, stdout=f"  {FAKE_TOKEN}\n")
        with mock.patch("telegram_transport.subprocess.run", return_value=good) as run_mock:
            self.assertEqual(read_token(), FAKE_TOKEN)
            cmd = run_mock.call_args[0][0]
            self.assertEqual(
                cmd,
                ["/usr/bin/security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", BOT_USERNAME, "-w"],
            )

        for bad_res in (
            mock.Mock(returncode=1, stdout=""),
            mock.Mock(returncode=0, stdout="not-a-token"),
            mock.Mock(returncode=0, stdout="123:bad!secret"),
            mock.Mock(returncode=0, stdout="abc:valid_secret"),
        ):
            with mock.patch("telegram_transport.subprocess.run", return_value=bad_res):
                with self.assertRaises(RuntimeError):
                    read_token()


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.projects_dir = self.root / "projects"
        self.projects_dir.mkdir()
        self.brain_dir = self.root / "brain"
        self.brain_dir.mkdir()

    def test_list_projects_filters_sidecar_malformed_and_sorts(self):
        write_project_json(
            self.projects_dir,
            "p-zeta",
            "zeta",
            folders=[{"folderUri": "file:///work/zeta"}],
        )
        write_project_json(
            self.projects_dir,
            "p-alpha",
            "Alpha",
            folders=[{"gitFolder": {"folderUri": "file:///work/alpha"}}],
        )
        write_project_json(self.projects_dir, "p-sidecar", "robotics/sidecar", sidecar=True)
        (self.projects_dir / "bad-res-list.json").write_text(
            json.dumps({"id": "p-listres", "name": "BadResList", "projectResources": []}),
            encoding="utf-8",
        )
        (self.projects_dir / "bad-res-str.json").write_text(
            json.dumps({"id": "p-strres", "name": "BadResStr", "projectResources": "invalid"}),
            encoding="utf-8",
        )
        (self.projects_dir / "broken.json").write_text("{not json", encoding="utf-8")

        client = AntigravityClient(projects_dir=self.projects_dir, brain_dir=self.brain_dir)
        projects = client.list_projects()
        self.assertEqual(
            projects,
            [
                {"id": "p-alpha", "name": "Alpha", "folders": ["file:///work/alpha"]},
                {"id": "p-listres", "name": "BadResList", "folders": []},
                {"id": "p-strres", "name": "BadResStr", "folders": []},
                {"id": "p-zeta", "name": "zeta", "folders": ["file:///work/zeta"]},
            ],
        )

    def test_rpc_bypasses_proxy_paginates_and_handles_not_found(self):
        write_project_json(self.projects_dir, "p1", "MainProj")
        write_project_json(self.projects_dir, "p-side", "SidecarProj", sidecar=True)

        requests_seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                lowered_headers = {k.lower(): v for k, v in self.headers.items()}
                requests_seen.append((self.path, lowered_headers, body))
                if self.path.endswith("/ListConversations"):
                    if not body.get("pageToken"):
                        resp = {
                            "conversations": [
                                {
                                    "id": "c-side",
                                    "metadata": {"projectId": "p-side"},
                                    "annotations": {"title": "Hidden"},
                                    "state": {"runState": "RUN_STATE_IDLE"},
                                },
                                {
                                    "id": "c-1",
                                    "metadata": {"projectId": "p1"},
                                    "annotations": {"title": "First"},
                                    "state": {"runState": "RUN_STATE_IDLE", "updateTime": "2026-12-06T01:00:00Z"},
                                },
                            ],
                            "nextPageToken": "page-2",
                        }
                    else:
                        resp = {
                            "conversations": [
                                {
                                    "id": "c-2",
                                    "metadata": {},
                                    "annotations": {},
                                    "state": {
                                        "summary": "API key: synthetic-summary-secret",
                                        "runState": "RUN_STATE_RUNNING",
                                    },
                                }
                            ]
                        }
                    raw = json.dumps(resp).encode()
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(raw)
                elif self.path.endswith("/GetConversation"):
                    if body["conversationId"] == "missing":
                        self.send_response(404)
                        self.end_headers()
                        self.wfile.write(json.dumps({"code": "not_found", "message": "gone"}).encode())
                    elif body["conversationId"] == "wrapped":
                        self.send_response(200)
                        self.end_headers()
                        self.wfile.write(
                            json.dumps(
                                {
                                    "conversation": {
                                        "id": "wrapped",
                                        "metadata": {"projectId": "p1"},
                                        "annotations": {"title": "Wrapped"},
                                        "state": {"runState": "RUN_STATE_IDLE"},
                                    }
                                }
                            ).encode()
                        )
                    else:
                        self.send_response(200)
                        self.end_headers()
                        self.wfile.write(
                            json.dumps(
                                {
                                    "id": body["conversationId"],
                                    "metadata": {"projectId": "p1"},
                                    "annotations": {"title": "Flat"},
                                    "state": {"runState": "RUN_STATE_IDLE"},
                                }
                            ).encode()
                        )
                elif self.path.endswith("/CreateConversation"):
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(
                        json.dumps(
                            {
                                "id": "c-new",
                                "metadata": {"projectId": body["projectId"]},
                                "annotations": {},
                                "state": {"runState": "RUN_STATE_IDLE"},
                            }
                        ).encode()
                    )

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        addr = f"127.0.0.1:{server.server_address[1]}"
        with mock.patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:9", "http_proxy": "http://127.0.0.1:9"}):
            client = AntigravityClient(
                ls_address=addr,
                csrf_token="csrf-123",
                projects_dir=self.projects_dir,
                brain_dir=self.brain_dir,
            )
            convs = client.list_conversations()
            self.assertEqual([c["conversation_id"] for c in convs], ["c-1", "c-2"])
            self.assertEqual(convs[0]["project_name"], "MainProj")
            self.assertEqual(convs[0]["title"], "First")
            self.assertEqual(convs[1]["project_name"], "No project")
            self.assertEqual(convs[1]["title"], "Antigravity chat")
            list_reqs = [r for r in requests_seen if r[0].endswith("/ListConversations")]
            self.assertEqual(list_reqs[0][2]["pageSize"], 100)
            self.assertEqual(inspect.signature(AntigravityClient.list_conversations).parameters["max_items"].default, 100)
            self.assertEqual(inspect.signature(AntigravityClient._rpc).parameters["timeout"].default, 35)

            self.assertEqual(client.get_conversation("wrapped")["title"], "Wrapped")
            self.assertEqual(client.get_conversation("flat")["title"], "Flat")
            with self.assertRaises(AntigravityError) as ctx:
                client.get_conversation("missing")
            self.assertTrue(ctx.exception.not_found)
            self.assertEqual(ctx.exception.status_code, 404)

            created = client.create_conversation("p1")
            self.assertEqual(created["conversation_id"], "c-new")
            self.assertEqual(created["title"], "Antigravity chat")
            create_req = [r for r in requests_seen if r[0].endswith("/CreateConversation")][0]
            self.assertNotIn("prompt", create_req[2])
            self.assertEqual(create_req[1].get("x-antigravity-csrf-token"), "csrf-123")
            self.assertEqual(create_req[1].get("connect-protocol-version"), "1")

    def test_send_message_as_user_argv_resolution(self):
        client_exe = AntigravityClient(agentapi_exe="/opt/antigravity/ls")
        ok = mock.Mock(returncode=0, stdout='{"ok": true}', stderr="")
        with mock.patch("antigravity_client.subprocess.run", return_value=ok) as run_mock:
            res = client_exe.send_message_as_user("conv-1", "hello")
            self.assertEqual(res, {"ok": True})
            self.assertEqual(
                run_mock.call_args[0][0],
                ["/opt/antigravity/ls", "agentapi", "send-message", "--as-user", "conv-1", "hello"],
            )
            self.assertFalse(run_mock.call_args.kwargs.get("shell", False))

        client_default = AntigravityClient(agentapi_exe="")
        with mock.patch("antigravity_client.subprocess.run", return_value=mock.Mock(returncode=0, stdout="", stderr="")) as run_mock:
            self.assertEqual(client_default.send_message_as_user("conv-1", "hi"), {})
            self.assertEqual(
                run_mock.call_args[0][0],
                [str(Path.home() / ".gemini/antigravity/bin/agentapi"), "send-message", "--as-user", "conv-1", "hi"],
            )

        failure = mock.Mock(returncode=2, stdout="/fixture/private/stdout.log", stderr="API key: fixture-stderr")
        with mock.patch("antigravity_client.subprocess.run", return_value=failure):
            with self.assertRaises(AntigravityError) as ctx:
                client_default.send_message_as_user("conv-1", "hi")
            self.assertFalse(ctx.exception.uncertain)
            self.assertEqual(str(ctx.exception), "agentapi exited with status 2")

        with mock.patch(
            "antigravity_client.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=["agentapi"], timeout=30),
        ):
            with self.assertRaises(AntigravityError) as ctx:
                client_default.send_message_as_user("conv-1", "hi")
            self.assertTrue(ctx.exception.uncertain)

        with mock.patch.dict(os.environ, {"ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:999"}, clear=False):
            os.environ.pop("ANTIGRAVITY_CSRF_TOKEN", None)
            client_env = AntigravityClient(ls_address="127.0.0.1:4242", csrf_token="explicit-csrf")
            with mock.patch("antigravity_client.subprocess.run", return_value=ok) as run_mock:
                client_env.send_message_as_user("conv-1", "env check")
                child_env = run_mock.call_args.kwargs["env"]
                self.assertEqual(child_env["ANTIGRAVITY_LS_ADDRESS"], "127.0.0.1:4242")
                self.assertEqual(child_env["ANTIGRAVITY_CSRF_TOKEN"], "explicit-csrf")


class TranscriptExtractionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.projects_dir = self.root / "projects"
        self.projects_dir.mkdir()
        self.brain_dir = self.root / "brain"
        self.brain_dir.mkdir()
        self.client = AntigravityClient(projects_dir=self.projects_dir, brain_dir=self.brain_dir)

    def test_truncated_content_prefers_full_transcript_and_non_tool_final(self):
        conv_id = "conv-t1"
        write_transcript(
            self.brain_dir,
            conv_id,
            [
                "{malformed json line",
                {"step_index": 3, "type": "USER_INPUT", "content": "<USER_REQUEST>\nSummarize repo\n</USER_REQUEST>"},
                {
                    "step_index": 4,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "content": "Intermediate tool note",
                    "tool_calls": [{"name": "read_file"}],
                },
                {
                    "step_index": 5,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "content": "Truncated pref",
                    "truncated_fields": ["content"],
                },
            ],
            full_steps=[
                {"step_index": 5, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "Full answer body from transcript_full"},
            ],
        )
        self.assertEqual(self.client.last_step_index(conv_id), 5)
        status, payload = self.client.extract_turn_reply(conv_id, 2, "Summarize repo", "RUN_STATE_IDLE")
        self.assertEqual(status, "final")
        self.assertEqual(payload["step_index"], 5)
        self.assertEqual(payload["user_step_index"], 3)
        self.assertEqual(payload["text"], "Full answer body from transcript_full")

    def test_ask_question_truncated_tool_calls_and_answered_later(self):
        conv_id = "conv-q"
        write_transcript(
            self.brain_dir,
            conv_id,
            [
                {"step_index": 10, "type": "USER_INPUT", "content": "Deploy?"},
                {
                    "step_index": 11,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [{"name": "ask_question", "args": {"questions": "[{\"question\":\"cut"}}],
                    "truncated_fields": ["tool_calls"],
                },
            ],
            full_steps=[
                {
                    "step_index": 11,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [
                        {
                            "name": "ask_question",
                            "args": {
                                "questions": [
                                    {"question": "Which option do you choose?", "options": ["Yes", "No"]}
                                ]
                            },
                        }
                    ],
                }
            ],
        )
        status, payload = self.client.extract_turn_reply(conv_id, 9, "Deploy?", "RUN_STATE_RUNNING")
        self.assertEqual(status, "question")
        self.assertEqual(payload["step_index"], 11)
        self.assertIn("Which option do you choose?", payload["text"])
        self.assertIn("1) Yes", payload["text"])
        self.assertIn("2) No", payload["text"])
        self.assertIn(
            "Answer the question in Antigravity Desktop. Updates will resume here after you answer.",
            payload["text"],
        )
        self.assertNotIn("Reply", payload["text"])

        status_dup, _ = self.client.extract_turn_reply(
            conv_id, 9, "Deploy?", "RUN_STATE_RUNNING", notified_question_steps=[11]
        )
        self.assertEqual(status_dup, "pending")

    def test_structured_private_questions_omit_all_text_before_flattening(self):
        variants = [
            {"questions": [{"question": "Private prompt", "isSecret": True}]},
            {"questions": [{"question": "Private prompt", "options": [
                {"label": "Private option", "metadata": {"is_secret": True}},
            ]}]},
            {"questions": json.dumps([{"question": {"text": "Private prompt", "visibility": "private"}}])},
            {"questions": [{"question": "Private prompt"}], "hidden": True},
            {"questions": '[{"question":"Private prompt","isSecret":true'},
        ]
        for index, args in enumerate(variants):
            with self.subTest(index=index):
                conv_id = f"private-question-{index}"
                write_transcript(
                    self.brain_dir, conv_id,
                    [
                        {"step_index": 1, "type": "USER_INPUT", "content": "Proceed"},
                        {
                            "step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE",
                            "tool_calls": [{"name": "ask_question", "args": args}],
                        },
                    ],
                )
                replies = (
                    self.client.extract_turn_reply(conv_id, 0, "Proceed", "RUN_STATE_RUNNING"),
                    self.client.inspect_proactive_turn(conv_id, "RUN_STATE_RUNNING"),
                )
                for status, payload in replies:
                    self.assertEqual(status, "question")
                    self.assertEqual(payload["text"], "Open Antigravity Desktop to review and answer the question.")

    def test_ask_question_with_parallel_generic_step_and_deduplication(self):
        conv_id = "conv-q-parallel"
        write_transcript(
            self.brain_dir,
            conv_id,
            [
                {"step_index": 1, "type": "USER_INPUT", "content": "Check files"},
                {
                    "step_index": 2,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [
                        {"name": "ask_question", "args": {"questions": [{"question": "Pick target?", "options": ["A", "B"]}]}}
                    ],
                },
                {"step_index": 3, "type": "GENERIC", "status": "DONE", "content": "parallel tool output"},
            ],
        )
        # Parallel GENERIC step after ask_question must NOT suppress question while running
        status, payload = self.client.extract_turn_reply(conv_id, 0, "Check files", "RUN_STATE_RUNNING")
        self.assertEqual(status, "question")
        self.assertEqual(payload["step_index"], 2)

        # Once notified, remains pending until turn finishes
        status2, _ = self.client.extract_turn_reply(
            conv_id, 0, "Check files", "RUN_STATE_RUNNING", notified_question_steps=[2]
        )
        self.assertEqual(status2, "pending")

        # When RUN_STATE_IDLE (or a subsequent PLANNER_RESPONSE arrives), proceed to final extraction
        write_transcript(
            self.brain_dir,
            conv_id,
            [
                {"step_index": 1, "type": "USER_INPUT", "content": "Check files"},
                {
                    "step_index": 2,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [
                        {"name": "ask_question", "args": {"questions": [{"question": "Pick target?", "options": ["A", "B"]}]}}
                    ],
                },
                {"step_index": 3, "type": "GENERIC", "status": "DONE", "content": "parallel tool output"},
                {"step_index": 4, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "Done using A"},
            ],
        )
        status3, _ = self.client.extract_turn_reply(conv_id, 0, "Check files", "RUN_STATE_RUNNING")
        self.assertEqual(status3, "pending")
        status4, final_payload = self.client.extract_turn_reply(conv_id, 0, "Check files", "RUN_STATE_IDLE")
        self.assertEqual(status4, "final")
        self.assertEqual(final_payload["text"], "Done using A")

        # Transcript deduplication keeps latest step_index record in both transcript.jsonl and transcript_full.jsonl
        conv_dedup = "conv-dedup"
        write_transcript(
            self.brain_dir,
            conv_dedup,
            [
                {"step_index": 1, "type": "USER_INPUT", "content": "Deduplicate"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "RUNNING", "content": "stale draft"},
                {
                    "step_index": 2,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "content": "cut",
                    "truncated_fields": ["content"],
                },
            ],
            full_steps=[
                {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "first full"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "latest full"},
            ],
        )
        status5, dedup_payload = self.client.extract_turn_reply(conv_dedup, 0, "Deduplicate", "RUN_STATE_IDLE")
        self.assertEqual(status5, "final")
        self.assertEqual(dedup_payload["text"], "latest full")

    def test_empty_turn_grace_window_and_user_fallback(self):
        conv_id = "conv-empty"
        write_transcript(
            self.brain_dir,
            conv_id,
            [
                {"step_index": 1, "type": "USER_INPUT", "content": "Completely rewritten text"},
                {"step_index": 2, "type": "GENERIC", "status": "DONE", "content": "tool ok"},
            ],
        )
        status, payload = self.client.extract_turn_reply(
            conv_id, 0, "Different prompt", "RUN_STATE_IDLE", idle_since=100.0, now=110.0
        )
        self.assertEqual(status, "pending")
        self.assertEqual(payload["user_step_index"], 1)

        status2, payload2 = self.client.extract_turn_reply(
            conv_id, 0, "Different prompt", "RUN_STATE_IDLE", idle_since=100.0, now=112.0
        )
        self.assertEqual(status2, "empty")
        self.assertEqual(payload2["user_step_index"], 1)


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state_dir = self.root / "state"
        self.projects_dir = self.root / "projects"
        self.projects_dir.mkdir()
        self.brain_dir = self.root / "brain"
        self.brain_dir.mkdir()

        write_project_json(self.projects_dir, "proj-a", "AlphaProj")
        write_project_json(self.projects_dir, "proj-b", "BetaProj")
        write_project_json(self.projects_dir, "proj-side", "internal/sidecar", sidecar=True)

        self.store = Store(self.state_dir)
        self.addCleanup(self.store.close)
        self.telegram = FakeTelegram()
        self.client = FakeAntigravityClient(self.projects_dir, self.brain_dir)
        for i in range(10):
            cid = f"conv-{i}"
            self.client.conversations[cid] = {
                "conversation_id": cid,
                "project_id": "proj-a" if i < 9 else "proj-b",
                "title": f"Chat {i}",
                "run_state": "RUN_STATE_RUNNING" if i == 0 else "RUN_STATE_IDLE",
                "update_time": "2026-12-06T12:00:00Z",
            }
        self.client.conversations["conv-sidecar"] = {
            "conversation_id": "conv-sidecar",
            "project_id": "proj-side",
            "title": "Internal",
            "run_state": "RUN_STATE_IDLE",
            "update_time": "2026-12-06T12:00:00Z",
        }
        self.bridge = Bridge(self.telegram, self.store, self.client, BOT_ID)

    def send_msg(self, update_id, text, **overrides):
        msg = {"from": OWNER, "chat": PRIVATE, "message_id": update_id, "text": text}
        msg.update(overrides)
        self.bridge.apply({"update_id": update_id, "message": msg})

    def send_cb(self, update_id, data, **overrides):
        cb = {
            "id": f"cb-{update_id}",
            "from": OWNER,
            "data": data,
            "message": {"chat": PRIVATE, "from": {"id": BOT_ID}},
        }
        cb.update(overrides)
        self.bridge.apply({"update_id": update_id, "callback_query": cb})

    def download(self, message, directory):
        self.assertFalse(self.store.db.in_transaction)
        self.assertEqual(directory, self.state_dir / "downloads")
        path = directory / "telegram-fixture" / "attachment.txt"
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_bytes(b"telegram fixture")
        return path

    def test_attachment_routing_keeps_original_selection_and_deduplicates(self):
        self.store.upsert_route("conv-1")
        self.store.set_setting("selected_conversation_id", "conv-1")
        self.store.upsert_route("conv-2")

        def download_and_change_selection(message, directory):
            self.store.set_setting("selected_conversation_id", "conv-2")
            return self.download(message, directory)

        with mock.patch.object(self.telegram, "receive_file", side_effect=download_and_change_selection,
                               create=True) as download:
            self.send_msg(1, None, document=DOCUMENT, caption="/notify off")
            self.send_msg(1, None, document=DOCUMENT)
            self.send_msg(2, None, document=DOCUMENT, message_id=1)
        download.assert_called_once()
        self.assertEqual(self.store.setting("proactive_enabled", "1"), "1")
        self.assertEqual(self.store.setting("offset"), "3")
        request = self.store.next_pending()
        self.assertEqual(request["conversation_id"], "conv-1")
        self.assertIn("`--conversation-id conv-1`", request["text"].splitlines()[0])
        self.assertIn("attachment.txt", request["text"])
        self.assertIn("User caption:\n/notify off", request["text"])
        self.bridge.process_deliveries()
        self.assertEqual(self.client.sent_calls, [("conv-1", request["text"])])

    def test_attachment_omits_flag_for_a_conversation_id_with_shell_metacharacters(self):
        unsafe_id = "conv;echo injected"
        self.store.upsert_route(unsafe_id)
        self.store.set_setting("selected_conversation_id", unsafe_id)
        with mock.patch.object(self.telegram, "receive_file", side_effect=self.download, create=True):
            self.send_msg(1, None, document=DOCUMENT)
        request = self.store.next_pending()
        self.assertEqual(request["conversation_id"], unsafe_id)
        self.assertNotIn("--conversation-id", request["text"])

    def test_bot_reply_waits_for_receipt_without_advancing_offset_on_lock_failure(self):
        self.store.upsert_route("conv-1")
        self.store.upsert_route("conv-2")
        self.store.set_setting("selected_conversation_id", "conv-2")
        reply = {"from": {"id": BOT_ID}, "message_id": 555}
        with mock.patch("bridge.upload_lock", side_effect=FileError("Lock unavailable")) as barrier:
            self.send_msg(1, "/help", reply_to_message=reply)
            barrier.assert_not_called()
            with self.assertRaisesRegex(TelegramError, "Lock unavailable"):
                self.send_msg(2, "reply", reply_to_message=reply)
        self.assertEqual(self.store.setting("offset"), "2")

        @contextmanager
        def wait_for_pending_upload(directory):
            self.assertEqual(directory, self.state_dir)
            self.assertFalse(self.store.db.in_transaction)
            with self.store.transaction():
                receipt = self.store.enqueue_outbox(OWNER_ID, None, conversation_id="conv-1")
                self.store.mark_outbox_sent(receipt, 555)
            yield

        with mock.patch("bridge.upload_lock", side_effect=wait_for_pending_upload):
            self.send_msg(2, "reply", reply_to_message=reply)
        self.assertEqual(self.store.next_pending()["conversation_id"], "conv-1")

    def test_attachments_enforce_private_known_route_and_cleanup(self):
        self.store.set_setting("selected_conversation_id", "missing")
        with mock.patch.object(self.telegram, "receive_file", create=True) as download:
            self.send_msg(1, None, document=DOCUMENT)
            self.store.upsert_route("conv-1")
            self.store.set_setting("selected_conversation_id", "conv-1")
            self.send_msg(2, None, document=DOCUMENT, **{"from": {"id": 2, "is_bot": False}})
            self.send_msg(3, None, document=DOCUMENT, chat={"id": OWNER_ID, "type": "supergroup"})
            self.send_msg(4, None, document=DOCUMENT, forward_origin={})
            self.send_msg(5, None, document=DOCUMENT, reply_to_story={})
            self.send_msg(6, None, document=DOCUMENT,
                          reply_to_message={"from": {"id": BOT_ID}, "message_id": 404})
            download.assert_not_called()
            download.side_effect = FileError("Telegram rejected this file.")
            self.send_msg(7, None, video_note={"file_id": "sample_note"})
        failure = self.store.db.execute("SELECT text FROM outbox ORDER BY id DESC LIMIT 1").fetchone()[0]
        self.assertIn("Telegram rejected this file.", failure)

        def download_and_remove_route(message, directory):
            with self.store.transaction():
                self.store.db.execute("DELETE FROM routes WHERE conversation_id='conv-1'")
            return self.download(message, directory)

        with mock.patch.object(self.telegram, "receive_file", side_effect=download_and_remove_route, create=True):
            self.send_msg(8, None, animation={"file_id": "sample_animation"})
        self.assertEqual(self.store.setting("offset"), "9")
        self.assertIsNone(self.store.next_pending())
        self.assertFalse(list((self.state_dir / "downloads").iterdir()))

    def test_send_file_cli_needs_no_sidecar_and_keeps_reply_mapping(self):
        self.store.upsert_route("conv-1")
        self.store.upsert_route("conv-2")
        self.store.set_setting("selected_conversation_id", "conv-1")
        source = self.root / "report.txt"
        source.write_bytes(b"report")

        def send(token, owner_id, path, caption):
            self.assertEqual((token, owner_id, path, caption), (FAKE_TOKEN, OWNER_ID, source, "[redacted]"))
            self.store.set_setting("selected_conversation_id", "conv-2")
            return 555

        argv = ["bridge.py", "--state", str(self.state_dir), "--send-file", str(source)]
        with (
            mock.patch("bridge.read_token", return_value=FAKE_TOKEN),
            mock.patch("bridge.os.umask"),
            mock.patch("bridge.AntigravityClient") as client,
            mock.patch.object(Telegram, "request", return_value={"username": BOT_USERNAME, "id": BOT_ID}) as request,
            mock.patch("bridge.send_file", side_effect=send) as upload,
            mock.patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            with mock.patch("sys.argv", argv + ["--caption", FAKE_TOKEN]):
                main()
            self.assertIn("555", stdout.getvalue())
            with mock.patch("sys.argv", argv + ["--conversation-id", "missing"]):
                with self.assertRaisesRegex(SystemExit, "known --conversation-id"):
                    main()
            upload.assert_called_once()
            request.assert_called_once_with("getMe")
            upload.side_effect = None
            upload.return_value = 556
            with mock.patch("sys.argv", argv + ["--conversation-id", "conv-1"]):
                main()
            upload.side_effect = FileError("Upload did not complete.")
            with mock.patch("sys.argv", argv + ["--conversation-id", "conv-1"]):
                with self.assertRaisesRegex(SystemExit, "Upload did not complete."):
                    main()
            client.assert_not_called()
        self.assertEqual(self.store.conversation_for_bot_message(OWNER_ID, 555), "conv-1")
        self.assertEqual(self.store.conversation_for_bot_message(OWNER_ID, 556), "conv-1")
        self.assertIsNone(self.store.next_outbox())
        with mock.patch.object(self.telegram, "receive_file", side_effect=self.download, create=True):
            self.send_msg(1, None, audio={"file_id": "sample_audio"},
                          reply_to_message={"from": {"id": BOT_ID}, "message_id": 555})
        self.assertEqual(self.store.next_pending()["conversation_id"], "conv-1")

    def test_permissions_0700_and_0600(self):
        self.assertEqual(stat.S_IMODE(self.state_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((self.state_dir / "state.sqlite3").stat().st_mode), 0o600)

        bad_dir = self.root / "public_state"
        bad_dir.mkdir(mode=0o755)
        os.chmod(bad_dir, 0o755)
        with self.assertRaises(RuntimeError):
            Store(bad_dir)

        symlink_dir = self.root / "symlink_state"
        symlink_dir.symlink_to(self.state_dir)
        with self.assertRaises(RuntimeError):
            Store(symlink_dir)

        bad_db_dir = self.root / "bad_db_state"
        bad_db_dir.mkdir(mode=0o700)
        os.chmod(bad_db_dir, 0o700)
        db_file = bad_db_dir / "state.sqlite3"
        db_file.write_text("", encoding="utf-8")
        os.chmod(db_file, 0o644)
        with self.assertRaises(RuntimeError):
            Store(bad_db_dir)

        with mock.patch("store.os.getuid", return_value=os.getuid() + 1):
            with self.assertRaises(RuntimeError):
                Store(self.state_dir)

        lock_bad_dir = self.root / "bad_lock_state"
        lock_bad_dir.mkdir(mode=0o700)
        os.chmod(lock_bad_dir, 0o700)
        lock_file = lock_bad_dir / "bridge.lock"
        lock_file.write_text("", encoding="utf-8")
        os.chmod(lock_file, 0o644)
        with mock.patch("sys.argv", ["bridge.py", "--state", str(lock_bad_dir)]):
            with self.assertRaises(SystemExit) as ctx:
                main()
            self.assertIn("0600", str(ctx.exception))

    def test_security_gates(self):
        self.store.set_setting("selected_conversation_id", "conv-1")
        self.send_msg(1, "other user", **{"from": {"id": 42, "is_bot": False}})
        self.send_msg(2, "bot user", **{"from": {"id": OWNER_ID, "is_bot": True}})
        self.send_msg(3, "missing is_bot", **{"from": {"id": OWNER_ID}})
        self.send_msg(4, "none is_bot", **{"from": {"id": OWNER_ID, "is_bot": None}})
        self.send_msg(5, "group", chat={"id": OWNER_ID, "type": "supergroup"})
        self.send_msg(6, "forwarded", forward_origin={"type": "user"})
        self.send_msg(7, "ext reply", external_reply={"origin": {}})
        self.send_msg(8, "story reply", reply_to_story={})
        self.send_msg(9, "reply to human", reply_to_message={"from": {"id": OWNER_ID}, "message_id": 1})
        self.send_msg(10, "reply with null from", reply_to_message={"from": None, "message_id": 1})
        self.send_msg(11, "/chats@OtherBot")
        self.send_msg(12, "/chats@")
        self.send_cb(13, "p:0", **{"from": {"id": 42, "is_bot": False}})
        self.send_cb(14, "p:0", message={"chat": PRIVATE, "from": None})
        self.assertFalse(owner_private({"id": OWNER_ID}, PRIVATE))
        self.assertIsNone(self.store.next_pending())
        self.assertEqual(self.telegram.calls, [])
        self.assertIsNone(self.store.next_outbox())

        self.send_msg(15, f"/help@{BOT_USERNAME.lower()}")
        self.bridge.drain_outbox()
        self.assertIn("Antigravity bridge commands", self.telegram.sent[-1]["text"])

        self.send_msg(16, "real prompt")
        pending = self.store.next_pending()
        self.assertEqual(pending["text"], "real prompt")

    def test_chats_projects_newchat_chat_status_help(self):
        self.send_msg(1, "/help")
        self.send_msg(2, "/start")
        self.send_msg(3, "/chat")
        self.bridge.drain_outbox()
        self.assertIn("Antigravity bridge commands", self.telegram.sent[0]["text"])
        self.assertIn("Antigravity bridge commands", self.telegram.sent[1]["text"])
        self.assertIn("No chat is selected", self.telegram.sent[2]["text"])

        self.send_msg(4, "/chats")
        self.bridge.drain_outbox()
        kb0 = json.loads(self.telegram.sent[-1]["reply_markup"])["inline_keyboard"]
        self.assertEqual(len(kb0), 10)  # 8 chats + nav + "Browse projects"
        self.assertTrue(kb0[0][0]["text"].startswith("⏳ AlphaProj · Chat 0"))
        self.assertNotIn("Internal", json.dumps(kb0))
        self.assertEqual(kb0[-2][0]["callback_data"], "p:1")
        self.assertEqual(kb0[-1][0]["callback_data"], "projlist:0")

        self.send_cb(5, "p:1")
        self.bridge.drain_outbox()
        kb1 = json.loads(self.telegram.sent[-1]["reply_markup"])["inline_keyboard"]
        self.assertEqual(len(kb1), 4)  # 2 chats + nav + "Browse projects"
        self.assertEqual(kb1[1][0]["text"], "BetaProj · Chat 9")

        self.send_cb(6, "projlist:0")
        self.bridge.drain_outbox()
        proj_kb = json.loads(self.telegram.sent[-1]["reply_markup"])["inline_keyboard"]
        self.assertEqual(proj_kb[0][0]["text"], "📁 AlphaProj")
        proj_b_cb = proj_kb[1][0]["callback_data"]
        self.assertTrue(proj_b_cb.startswith("proj:"))

        self.send_cb(7, proj_b_cb)
        self.bridge.drain_outbox()
        pchat_kb = json.loads(self.telegram.sent[-1]["reply_markup"])["inline_keyboard"]
        self.assertEqual(pchat_kb[0][0]["text"], "Chat 9")
        self.assertEqual(pchat_kb[-1][0]["text"], "➕ New chat")
        newchat_cb = pchat_kb[-1][0]["callback_data"]

        self.send_cb(8, newchat_cb)
        self.bridge.drain_outbox()
        self.assertEqual(self.store.setting("selected_conversation_id"), "conv-created-1")
        self.assertIn("Created and selected", self.telegram.sent[-1]["text"])

        self.send_msg(9, "/chat")
        self.bridge.drain_outbox()
        self.assertIn("State · idle", self.telegram.sent[-1]["text"])

        self.send_msg(10, "first task")
        self.bridge.process_deliveries()
        self.send_msg(11, "/status")
        self.bridge.drain_outbox()
        self.assertIn("awaiting reply", self.telegram.sent[-1]["text"])

    def test_chat_and_project_menus_hide_unsafe_live_and_cached_names(self):
        private_project = "/Users/fixture/private-project"
        private_title = "API key: synthetic-menu-secret"
        write_project_json(self.projects_dir, "proj-a", private_project)
        self.client.conversations["conv-0"]["title"] = private_title
        self.client.conversations["conv-2"]["title"] = "Label with fake-csrf"

        self.send_msg(1, "/chats")
        self.bridge.drain_outbox()
        chats = json.loads(self.telegram.sent[-1]["reply_markup"])["inline_keyboard"]
        self.assertEqual(chats[0][0]["text"], "⏳ Antigravity project · Antigravity chat")
        self.assertEqual(chats[1][0]["text"], "Antigravity project · Chat 1")
        self.assertEqual(chats[2][0]["text"], "Antigravity project · Antigravity chat")
        chat_callback = chats[0][0]["callback_data"]

        self.send_cb(2, "p:0")
        self.bridge.drain_outbox()
        self.assertEqual(self.client.list_calls, [(None, 100)])
        self.assertEqual(json.loads(self.telegram.sent[-1]["reply_markup"])["inline_keyboard"], chats)

        self.send_cb(3, chat_callback)
        self.send_msg(4, "/chat")
        self.bridge.drain_outbox()
        for message in self.telegram.sent[-2:]:
            self.assertIn("Antigravity project · Antigravity chat", message["text"])
        self.assertEqual(self.store.setting("selected_conversation_id"), "conv-0")

        self.client.fail_get = True
        self.send_cb(5, chat_callback)
        self.send_msg(6, "/chat")
        self.send_msg(7, "fixture prompt")
        self.send_msg(8, "/status")
        self.bridge.drain_outbox()
        for message in self.telegram.sent[-3:-1]:
            self.assertIn("Antigravity project · Antigravity chat", message["text"])
            self.assertIn("unavailable", message["text"])
        self.assertIn("queued (Antigravity chat)", self.telegram.sent[-1]["text"])

        self.client.fail_get = False
        self.send_msg(9, "/projects")
        self.bridge.drain_outbox()
        projects = json.loads(self.telegram.sent[-1]["reply_markup"])["inline_keyboard"]
        self.assertEqual(projects[0][0]["text"], "📁 Antigravity project")
        self.assertEqual(projects[1][0]["text"], "📁 BetaProj")
        self.send_cb(10, projects[0][0]["callback_data"])
        self.bridge.drain_outbox()
        self.assertIn("the project “Antigravity project”", self.telegram.sent[-1]["text"])
        project_chats = json.loads(self.telegram.sent[-1]["reply_markup"])["inline_keyboard"]
        self.assertEqual(project_chats[0][0]["text"], "⏳ Antigravity chat")

        self.send_cb(11, project_chats[-1][0]["callback_data"])
        self.bridge.drain_outbox()
        self.assertEqual(self.client.created_calls[0]["project_id"], "proj-a")
        self.assertIn("Antigravity project · Antigravity chat", self.telegram.sent[-1]["text"])
        for sent in self.telegram.sent:
            self.assertNotIn(private_project, str(sent))
            self.assertNotIn("synthetic-menu-secret", str(sent))

    def test_project_menu_preserves_a_user_supplied_localized_name(self):
        project_name = "\u041f\u0440\u043e\u0435\u043a\u0442 Antigravity"
        write_project_json(self.projects_dir, "proj-a", project_name)
        self.send_msg(1, "/projects")
        self.bridge.drain_outbox()
        projects = json.loads(self.telegram.sent[-1]["reply_markup"])["inline_keyboard"]
        self.assertIn(f"📁 {project_name}", [row[0]["text"] for row in projects])

    def test_busy_deferral_then_idle_dispatch_and_transcript_reply(self):
        write_transcript(
            self.brain_dir,
            "conv-0",
            [{"step_index": 2, "type": "USER_INPUT", "content": "old"}],
        )
        self.store.set_setting("selected_conversation_id", "conv-0")
        self.send_msg(1, "run check")

        # conv-0 is RUN_STATE_RUNNING: must defer as 'new'
        self.assertFalse(self.bridge.process_deliveries())
        self.assertEqual(self.client.sent_calls, [])
        self.assertEqual(self.store.next_pending()["state"], "new")

        # Transition to idle -> dispatch captures baseline_step=2
        self.client.conversations["conv-0"]["run_state"] = "RUN_STATE_IDLE"
        self.assertTrue(self.bridge.process_deliveries())
        self.assertEqual(self.client.sent_calls, [("conv-0", "run check")])
        in_flight = self.store.in_flight()
        self.assertEqual(len(in_flight), 1)
        self.assertEqual(in_flight[0]["baseline_step"], 2)

        # Agent asks question, then finishes with >3500 char reply
        write_transcript(
            self.brain_dir,
            "conv-0",
            [
                {"step_index": 2, "type": "USER_INPUT", "content": "old"},
                {"step_index": 3, "type": "USER_INPUT", "content": "<USER_REQUEST>\nrun check\n</USER_REQUEST>"},
                {
                    "step_index": 4,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [
                        {"name": "ask_question", "args": {"questions": [{"question": "Continue?", "options": ["Yes", "No"]}]}}
                    ],
                },
            ],
        )
        self.client.conversations["conv-0"]["run_state"] = "RUN_STATE_RUNNING"
        self.bridge.poll_replies(now=100.0)
        self.bridge.poll_replies(now=101.0)  # dedup check
        self.bridge.drain_outbox()
        question_msgs = [m for m in self.telegram.sent if "Continue?" in m["text"]]
        self.assertEqual(len(question_msgs), 1)
        question = question_msgs[0]["text"]
        self.assertTrue(question.startswith("❓ AlphaProj · Chat 0 · Reply needed\n\n"))
        self.assertIn("1) Yes", question)
        self.assertIn("2) No", question)
        self.assertIn("Answer the question in Antigravity Desktop", question)
        self.assertEqual(question.count("❓"), 1)
        q_msg_id = 100  # first sent message

        long_reply = ("Line of text 🚀\n" * 2300).strip()
        write_transcript(
            self.brain_dir,
            "conv-0",
            [
                {"step_index": 2, "type": "USER_INPUT", "content": "old"},
                {"step_index": 3, "type": "USER_INPUT", "content": "<USER_REQUEST>\nrun check\n</USER_REQUEST>"},
                {
                    "step_index": 4,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [
                        {"name": "ask_question", "args": {"questions": [{"question": "Continue?", "options": ["Yes", "No"]}]}}
                    ],
                },
                {"step_index": 5, "type": "GENERIC", "status": "DONE", "content": "Yes"},
                {
                    "step_index": 6,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "content": "short",
                    "truncated_fields": ["content"],
                },
            ],
            full_steps=[
                {"step_index": 6, "type": "PLANNER_RESPONSE", "status": "DONE", "content": long_reply}
            ],
        )
        self.client.conversations["conv-0"]["run_state"] = "RUN_STATE_IDLE"
        self.bridge.poll_replies(now=105.0)
        self.bridge.drain_outbox()

        replies = [m["text"] for m in self.telegram.sent if m["text"] != question]
        self.assertGreater(len(replies), 1)
        self.assertTrue(all(0 < len(reply.encode("utf-16-le")) // 2 <= REPLY_LIMIT for reply in replies))
        self.assertEqual("".join(replies), "✅ AlphaProj · Chat 0 · Done\n\n" + long_reply)
        self.assertTrue(all(message["chat_id"] == OWNER_ID for message in self.telegram.sent))
        self.assertEqual(self.store.in_flight(), [])

        # Switch selected chat to conv-1, then reply to bot's message from conv-0
        self.store.set_setting("selected_conversation_id", "conv-1")
        self.send_msg(
            2,
            "follow up on conv-0",
            reply_to_message={"from": {"id": BOT_ID}, "message_id": q_msg_id},
        )
        self.assertEqual(self.store.next_pending()["conversation_id"], "conv-0")

        # Reply to unknown bot message notifies cleanly instead of misrouting
        self.send_msg(
            3,
            "unknown reply",
            reply_to_message={"from": {"id": BOT_ID}, "message_id": 99999},
        )
        self.bridge.drain_outbox()
        self.assertIn("not found", self.telegram.sent[-1]["text"])

    def test_send_error_and_missing_user_input_timeout(self):
        self.store.set_setting("selected_conversation_id", "conv-1")
        self.client.fail_send = "CLI error /fixture/private/send.log API key: fixture-send-secret"
        self.send_msg(1, "will fail")
        self.assertFalse(self.bridge.process_deliveries())
        self.bridge.drain_outbox()
        self.assertEqual(self.telegram.sent[-1]["text"], "⚠️ Could not send request #1 to Antigravity.")
        self.assertIsNone(self.store.next_pending())

        self.client.fail_send = None
        self.send_msg(2, "never logged")
        self.assertTrue(self.bridge.process_deliveries())
        self.bridge.poll_replies(now=1000.0)
        self.assertEqual(len(self.store.in_flight()), 1)
        self.bridge.poll_replies(now=1031.0)
        self.bridge.drain_outbox()
        self.assertEqual(self.store.in_flight(), [])
        self.assertIn("did not confirm", self.telegram.sent[-1]["text"])

    def test_outbox_redacts_token(self):
        self.store.enqueue_outbox(OWNER_ID, f"Leak check {FAKE_TOKEN}")
        self.bridge.drain_outbox()
        self.assertEqual(self.telegram.sent[-1]["text"], "Leak check [redacted]")
        self.assertNotIn(FAKE_TOKEN, self.telegram.sent[-1]["text"])

    def test_outbox_error_isolation_and_adaptive_polling(self):
        # Invalid row fails cleanly; TelegramError claims current row and leaves subsequent ready row intact.
        bad_id = self.store.enqueue_outbox(42, "forbidden recipient")
        first_id = self.store.enqueue_outbox(OWNER_ID, "first valid")
        second_id = self.store.enqueue_outbox(OWNER_ID, "second valid")
        self.telegram.fail_method = "sendMessage"
        self.bridge.drain_outbox()
        rows = {
            row["id"]: row["state"]
            for row in self.store.db.execute("SELECT id, state FROM outbox").fetchall()
        }
        self.assertEqual(rows[bad_id], "failed")
        self.assertEqual(rows[first_id], "claimed")
        self.assertEqual(rows[second_id], "ready")

        self.telegram.fail_method = None
        self.bridge.drain_outbox()
        rows_after = {
            row["id"]: row["state"]
            for row in self.store.db.execute("SELECT id, state FROM outbox").fetchall()
        }
        self.assertEqual(rows_after[first_id], "claimed")
        self.assertEqual(rows_after[second_id], "sent")

        # Idle tick uses timeout=5; running conversation uses timeout=1; active work uses timeout=1;
        # 6-day old offset resets to 0.
        self.client.conversations["conv-0"]["run_state"] = "RUN_STATE_IDLE"
        self.bridge._last_proactive_poll = None
        self.bridge.tick()
        last_poll = [c for c in self.telegram.calls if c[0] == "getUpdates"][-1][1]
        self.assertEqual(last_poll["timeout"], IDLE_GETUPDATES_TIMEOUT_SECONDS)

        self.client.conversations["conv-0"]["run_state"] = "RUN_STATE_RUNNING"
        self.bridge._last_proactive_poll = None
        self.bridge.tick()
        last_poll = [c for c in self.telegram.calls if c[0] == "getUpdates"][-1][1]
        self.assertEqual(last_poll["timeout"], ACTIVE_GETUPDATES_TIMEOUT_SECONDS)

        self.client.conversations["conv-0"]["run_state"] = "RUN_STATE_IDLE"
        self.bridge._last_proactive_poll = None
        self.store.set_setting("selected_conversation_id", "conv-0")
        self.send_msg(50, "active work")
        self.store.set_setting("last_update", 1)  # far in the past (> 6 days)
        self.bridge.tick()
        last_poll = [c for c in self.telegram.calls if c[0] == "getUpdates"][-1][1]
        self.assertEqual(last_poll["timeout"], ACTIVE_GETUPDATES_TIMEOUT_SECONDS)
        self.assertEqual(last_poll["offset"], 0)

        # When offset is already 0 and last_update is stale, idle tick must NOT write SQLite
        self.store.set_setting("last_update", 1)
        with mock.patch.object(self.store, "set_setting", wraps=self.store.set_setting) as set_spy:
            self.bridge.tick()
            self.assertEqual(set_spy.call_count, 0)

    def test_claimed_state_uncertain_timeout_recovery_and_failure(self):
        self.assertEqual(STATUS_LABELS["claimed"], "sending")
        self.store.set_setting("selected_conversation_id", "conv-1")

        # Direct mark_delivered from 'new' remains backward compatible
        direct_id = self.store.enqueue_inbox(OWNER_ID, OWNER_ID, 900, "conv-2", "compat")
        self.assertTrue(self.store.mark_delivered(direct_id, 4))
        self.assertTrue(self.store.mark_answered(direct_id))

        # TimeoutExpired during send_message_as_user keeps row in 'claimed', blocks second prompt on conv-1
        write_transcript(
            self.brain_dir,
            "conv-1",
            [{"step_index": 1, "type": "USER_INPUT", "content": "earlier"}],
        )
        self.client.fail_send = "agentapi send-message timed out"
        self.client.fail_send_uncertain = True
        self.send_msg(1, "uncertain prompt")
        self.send_msg(2, "queued behind claimed")
        self.assertFalse(self.bridge.process_deliveries())
        claimed = self.store.claimed_rows()
        self.assertEqual(len(claimed), 1)
        self.assertEqual(claimed[0]["state"], "claimed")
        self.assertEqual(claimed[0]["baseline_step"], 1)
        # Second prompt on same conversation must remain blocked while first is 'claimed'
        self.assertIsNone(self.store.next_pending())
        self.assertTrue(self.store.has_active_work())

        self.send_msg(3, "/status")
        self.bridge.drain_outbox()
        self.assertIn("sending", self.telegram.sent[-1]["text"])

        # Subcase A: USER_INPUT appears in transcript -> promote 'claimed' -> 'delivered' and extract reply
        write_transcript(
            self.brain_dir,
            "conv-1",
            [
                {"step_index": 1, "type": "USER_INPUT", "content": "earlier"},
                {"step_index": 2, "type": "USER_INPUT", "content": "<USER_REQUEST>\nuncertain prompt\n</USER_REQUEST>"},
                {"step_index": 3, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "Recovered answer"},
            ],
        )
        self.bridge.poll_replies(now=500.0)
        self.bridge.drain_outbox()
        self.assertEqual(self.store.claimed_rows(), [])
        self.assertEqual(self.store.in_flight(), [])
        self.assertIn("Recovered answer", self.telegram.sent[-1]["text"])

        # Now second prompt unblocks and hits TimeoutExpired without matching USER_INPUT -> fails after 30s idle
        self.assertFalse(self.bridge.process_deliveries())
        claimed_second = self.store.claimed_rows()
        self.assertEqual(len(claimed_second), 1)
        second_id = claimed_second[0]["id"]
        # Unrelated USER_INPUT in transcript must NOT falsely confirm uncertain claimed row
        write_transcript(
            self.brain_dir,
            "conv-1",
            [
                {"step_index": 1, "type": "USER_INPUT", "content": "earlier"},
                {"step_index": 2, "type": "USER_INPUT", "content": "uncertain prompt"},
                {"step_index": 3, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "Recovered answer"},
                {"step_index": 4, "type": "USER_INPUT", "content": "completely different desktop prompt"},
            ],
        )
        self.bridge.poll_replies(now=1000.0)
        self.assertEqual(len(self.store.claimed_rows()), 1)
        self.bridge.poll_replies(now=1031.0)
        self.bridge.drain_outbox()
        self.assertEqual(self.store.claimed_rows(), [])
        self.assertEqual(self.store.in_flight(), [])
        self.assertIn("did not confirm delivery", self.telegram.sent[-1]["text"])
        row2 = self.store.db.execute("SELECT state, evidence FROM inbox WHERE id=?", (second_id,)).fetchone()
        self.assertEqual(row2["state"], "failed")
        self.assertIn("uncertain_send_unconfirmed", row2["evidence"])

    def test_atomic_offset_and_enqueue_inbox_rollback(self):
        self.store.set_setting("selected_conversation_id", "conv-1")
        self.send_msg(1, "ok first")
        self.assertEqual(self.store.setting("offset"), "2")

        with mock.patch.object(
            self.store,
            "enqueue_inbox",
            side_effect=sqlite3.OperationalError("simulated db error"),
        ):
            with self.assertRaises(sqlite3.OperationalError):
                self.send_msg(2, "must roll back")

        # Offset must NOT advance on enqueue_inbox failure
        self.assertEqual(self.store.setting("offset"), "2")
        count = self.store.db.execute("SELECT COUNT(*) FROM inbox").fetchone()[0]
        self.assertEqual(count, 1)

        # Retrying update_id=2 now succeeds cleanly
        self.send_msg(2, "must roll back")
        self.assertEqual(self.store.setting("offset"), "3")
        count_after = self.store.db.execute("SELECT COUNT(*) FROM inbox").fetchone()[0]
        self.assertEqual(count_after, 2)

    def test_conversation_snapshot_cache_and_batch_callback_ack(self):
        with mock.patch("bridge.time.monotonic", return_value=100.0):
            self.send_msg(1, "/chats")
            self.assertEqual(len(self.client.list_calls), 1)

            # Pagination reuses cached snapshot within TTL
            self.send_cb(2, "p:1")
            self.send_cb(3, "p:0")
            self.assertEqual(len(self.client.list_calls), 1)

            # Project chats cache per project_id
            self.send_cb(4, "projlist:0")
            self.bridge.drain_outbox()
            proj_kb = json.loads(self.telegram.sent[-1]["reply_markup"])["inline_keyboard"]
            proj_a_cb = proj_kb[0][0]["callback_data"]
            proj_a_route = proj_a_cb.split(":")[1]
            self.send_cb(5, proj_a_cb)
            self.send_cb(6, f"pchat:{proj_a_route}:1")
            self.assertEqual(len(self.client.list_calls), 2)

            # newchat invalidates cache
            self.send_cb(7, f"newchat:{proj_a_route}")
            self.send_cb(8, "p:0")
            self.assertEqual(len(self.client.list_calls), 3)

            # /projects invalidates cache
            self.send_msg(9, "/projects")
            self.send_cb(10, "p:0")
            self.assertEqual(len(self.client.list_calls), 4)

        # TTL expiration refreshes on pagination
        with mock.patch("bridge.time.monotonic", return_value=100.0 + CONVERSATION_CACHE_TTL_SECONDS + 1.0):
            self.send_cb(11, "p:1")
            self.assertEqual(len(self.client.list_calls), 5)

        # Batched tick() acknowledges valid owner callbacks BEFORE slow /chats RPC
        timeline = []
        orig_request = self.telegram.request
        orig_list = self.client.list_conversations

        def tracked_request(method, **params):
            if method == "answerCallbackQuery":
                timeline.append(("ack", params["callback_query_id"]))
            return orig_request(method, **params)

        def tracked_list(project_id=None, max_items=100):
            timeline.append(("list", project_id))
            return orig_list(project_id=project_id, max_items=max_items)

        self.telegram.request = tracked_request
        self.client.list_conversations = tracked_list
        self.store.set_setting("proactive_enabled", "0")
        self.telegram.updates = [
            {"update_id": 20, "message": {"from": OWNER, "chat": PRIVATE, "message_id": 20, "text": "/chats"}},
            {
                "update_id": 21,
                "callback_query": {
                    "id": "cb-fast",
                    "from": OWNER,
                    "data": "p:1",
                    "message": {"chat": PRIVATE, "from": {"id": BOT_ID}},
                },
            },
            {
                "update_id": 22,
                "callback_query": {
                    "id": "cb-untrusted",
                    "from": {"id": 42, "is_bot": False},
                    "data": "p:0",
                    "message": {"chat": PRIVATE, "from": {"id": BOT_ID}},
                },
            },
        ]
        self.bridge.tick()
        self.assertEqual(timeline, [("ack", "cb-fast"), ("list", None)])

    def test_resilience_defensive_guards_and_main_loop(self):
        # Bridge._redact redacts both bot token and client.csrf_token even with FakeTelegram
        self.store.enqueue_outbox(OWNER_ID, f"Secrets {FAKE_TOKEN} and fake-csrf")
        self.bridge.drain_outbox()
        self.assertNotIn(FAKE_TOKEN, self.telegram.sent[-1]["text"])
        self.assertNotIn("fake-csrf", self.telegram.sent[-1]["text"])

        # sendMessage receipt with chat=None does not raise AttributeError
        bad_id = self.store.enqueue_outbox(OWNER_ID, "receipt check")
        with mock.patch.object(self.telegram, "request", return_value={"chat": None, "message_id": 5}):
            self.assertFalse(self.bridge.flush_outbox())
        row = self.store.db.execute("SELECT state FROM outbox WHERE id=?", (bad_id,)).fetchone()
        self.assertEqual(row["state"], "claimed")

        # _show_projects handles unexpected errors cleanly
        with mock.patch.object(self.client, "list_projects", side_effect=RuntimeError("boom")):
            self.send_msg(1, "/projects")
        self.bridge.drain_outbox()
        self.assertIn("Could not load Antigravity projects", self.telegram.sent[-1]["text"])

        # main() catches unexpected non-fatal exception, redacts secrets, sleeps, and exits on TelegramConflict
        loop_dir = self.root / "main_loop_state"
        fake_tg_instance = mock.Mock()
        fake_tg_instance.request.side_effect = [
            {"id": BOT_ID, "username": BOT_USERNAME},
            {"url": ""},
            True,
            True,
        ]
        fake_tg_instance.redact.side_effect = lambda s: s.replace("secret-csrf", "[redacted]")
        fake_bridge_instance = mock.Mock()
        fake_bridge_instance._redact.side_effect = fake_tg_instance.redact
        fake_bridge_instance.tick.side_effect = [
            RuntimeError("unexpected secret-csrf failure"),
            TelegramConflict("getUpdates"),
        ]
        fake_client = mock.Mock(csrf_token="secret-csrf")

        stderr_buf = io.StringIO()
        with (
            mock.patch("sys.argv", ["bridge.py", "--state", str(loop_dir)]),
            mock.patch("bridge.read_token", return_value=FAKE_TOKEN),
            mock.patch("bridge.AntigravityClient", return_value=fake_client),
            mock.patch("bridge.Telegram", return_value=fake_tg_instance),
            mock.patch("bridge.Bridge", return_value=fake_bridge_instance),
            mock.patch("bridge.time.sleep") as sleep_mock,
            mock.patch("sys.stderr", stderr_buf),
        ):
            with self.assertRaises(SystemExit) as ctx:
                main()
            self.assertIn("Telegram reported another active ingress", str(ctx.exception))
        self.assertIn("[redacted]", stderr_buf.getvalue())
        self.assertNotIn("secret-csrf", stderr_buf.getvalue())
        self.assertEqual(sleep_mock.call_count, 5)

    def test_configure_menu_registers_commands_and_tolerates_errors(self):
        self.assertIn("setMyCommands", ALLOWED_METHODS)
        self.assertIn("setChatMenuButton", ALLOWED_METHODS)

        tg = FakeTelegram()
        configure_menu(tg)
        self.assertEqual(len(tg.calls), 2)

        cmd_method, cmd_params = tg.calls[0]
        self.assertEqual(cmd_method, "setMyCommands")
        parsed_commands = json.loads(cmd_params["commands"])
        self.assertEqual(parsed_commands, BOT_COMMANDS)
        self.assertEqual(
            [item["command"] for item in parsed_commands],
            ["chats", "projects", "chat", "status", "notify", "help"],
        )

        btn_method, btn_params = tg.calls[1]
        self.assertEqual(btn_method, "setChatMenuButton")
        self.assertEqual(json.loads(btn_params["menu_button"]), {"type": "commands"})

        for failing_method in ("setMyCommands", "setChatMenuButton"):
            failing_tg = FakeTelegram()
            failing_tg.fail_method = failing_method
            stderr_buf = io.StringIO()
            with mock.patch("sys.stderr", stderr_buf):
                configure_menu(failing_tg)
            self.assertIn(f"Failed to configure Telegram menu: {failing_method}", stderr_buf.getvalue())


class LifecycleAndProactiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.state_dir = self.root / "state"
        self.projects_dir = self.root / "projects"
        self.projects_dir.mkdir()
        self.brain_dir = self.root / "brain"
        self.brain_dir.mkdir()

        write_project_json(self.projects_dir, "proj-a", "AlphaProj")
        write_project_json(self.projects_dir, "proj-side", "internal/sidecar", sidecar=True)

        self.store = Store(self.state_dir)
        self.addCleanup(self.store.close)
        self.telegram = FakeTelegram()
        self.client = FakeAntigravityClient(self.projects_dir, self.brain_dir)
        self.bridge = Bridge(self.telegram, self.store, self.client, BOT_ID)

    def send_msg(self, update_id, text, **overrides):
        msg = {"from": OWNER, "chat": PRIVATE, "message_id": update_id, "text": text}
        msg.update(overrides)
        self.bridge.apply({"update_id": update_id, "message": msg})

    def test_list_conversations_excludes_child_conversations(self):
        write_project_json(self.projects_dir, "p1", "MainProj")

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                resp = {
                    "conversations": [
                        {
                            "id": "parent-1",
                            "metadata": {"projectId": "p1"},
                            "annotations": {"title": "Top Level"},
                            "state": {"runState": "RUN_STATE_IDLE"},
                        },
                        {
                            "id": "child-1",
                            "metadata": {"projectId": "p1", "parentConversationId": "parent-1"},
                            "annotations": {"title": "Subagent"},
                            "state": {"runState": "RUN_STATE_RUNNING"},
                        },
                        {
                            "id": "child-ws",
                            "metadata": {"projectId": "p1", "parentConversationId": "   "},
                            "annotations": {"title": "Blank Parent"},
                            "state": {"runState": "RUN_STATE_IDLE"},
                        },
                    ]
                }
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(resp).encode("utf-8"))

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        client = AntigravityClient(
            ls_address=f"127.0.0.1:{server.server_address[1]}",
            csrf_token="csrf-x",
            projects_dir=self.projects_dir,
            brain_dir=self.brain_dir,
        )
        convs = client.list_conversations()
        self.assertEqual([c["conversation_id"] for c in convs], ["parent-1", "child-ws"])
        self.assertEqual(convs[0]["parent_conversation_id"], "")
        normalized = AntigravityClient._normalize_conversation(
            {
                "id": "child-1",
                "metadata": {"projectId": "p1", "parentConversationId": "  parent-1  "},
                "annotations": {"title": "Sub"},
                "state": {"runState": "RUN_STATE_IDLE"},
            },
            {"p1": "MainProj"},
        )
        self.assertEqual(normalized["parent_conversation_id"], "parent-1")

    def test_parent_death_watcher_ppid_change_orphan_and_kqueue_fallback(self):
        # Initial ppid <= 1 does nothing
        noop_called = []
        orphan_watcher = ParentDeathWatcher(lambda: noop_called.append(True), ppid_fn=lambda: 1)
        orphan_watcher.start()
        orphan_watcher.stop()
        self.assertEqual(noop_called, [])

        # Fake ppid triggers kqueue fallback (ProcessLookupError) and detects change cleanly
        ppids = iter([999991, 999991, 999991, 1])

        def next_ppid():
            return next(ppids, 1)

        fired = threading.Event()
        stderr_buf = io.StringIO()
        with mock.patch("sys.stderr", stderr_buf):
            watcher = ParentDeathWatcher(fired.set, ppid_fn=next_ppid, poll_interval=0.02)
            watcher.start()
            self.assertTrue(fired.wait(timeout=1.5))
            watcher.stop()
        self.assertIn("Parent process exited; shutting down bridge cleanly", stderr_buf.getvalue())

        # Explicit kqueue OSError fallback
        state = {"ppid": 4242}
        fired2 = threading.Event()
        stderr_buf2 = io.StringIO()
        with (
            mock.patch("bridge.select.kqueue", side_effect=OSError("disabled")),
            mock.patch("sys.stderr", stderr_buf2),
        ):
            watcher2 = ParentDeathWatcher(fired2.set, ppid_fn=lambda: state["ppid"], poll_interval=0.02)
            watcher2.start()
            state["ppid"] = 1
            self.assertTrue(fired2.wait(timeout=1.5))
            watcher2.stop()
        self.assertIn("Parent process exited; shutting down bridge cleanly", stderr_buf2.getvalue())

    def test_acquire_lock_with_retry_and_missing_ls_address(self):
        attempts = {"n": 0}
        now = {"t": 0.0}
        sleeps = []

        def fake_flock(_file, _flags):
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise BlockingIOError("locked")

        ok = acquire_lock_with_retry(
            object(),
            timeout=5.0,
            interval=0.5,
            monotonic_fn=lambda: now["t"],
            sleep_fn=lambda d: (sleeps.append(d), now.__setitem__("t", now["t"] + d)),
            flock_fn=fake_flock,
        )
        self.assertTrue(ok)
        self.assertEqual(attempts["n"], 3)
        self.assertEqual(sleeps, [0.5, 0.5])

        # Expires cleanly
        now["t"] = 0.0
        expired = acquire_lock_with_retry(
            object(),
            timeout=1.0,
            interval=0.5,
            monotonic_fn=lambda: now["t"],
            sleep_fn=lambda d: now.__setitem__("t", now["t"] + d),
            flock_fn=mock.Mock(side_effect=BlockingIOError("busy")),
        )
        self.assertFalse(expired)

        # Stops immediately when should_stop becomes True
        stopped = acquire_lock_with_retry(
            object(),
            timeout=15.0,
            interval=0.5,
            should_stop=lambda: True,
            flock_fn=mock.Mock(side_effect=AssertionError("should not flock")),
        )
        self.assertFalse(stopped)

        # main() refuses empty ANTIGRAVITY_LS_ADDRESS
        empty_ls_dir = self.root / "empty_ls_state"
        with (
            mock.patch("sys.argv", ["bridge.py", "--state", str(empty_ls_dir)]),
            mock.patch.dict(os.environ, {"ANTIGRAVITY_LS_ADDRESS": ""}, clear=False),
        ):
            with self.assertRaises(SystemExit) as ctx:
                main()
            self.assertIn("ANTIGRAVITY_LS_ADDRESS", str(ctx.exception))

    def test_ls_health_watchdog_and_main_restart_exit_code(self):
        self.client.conversations["c1"] = {
            "conversation_id": "c1",
            "project_id": "proj-a",
            "title": "Watchdog",
            "run_state": "RUN_STATE_IDLE",
        }
        # not_found does not increment consecutive_ls_errors
        self.bridge._record_ls_error(AntigravityError("missing", status_code=404, not_found=True))
        self.assertEqual(self.bridge.consecutive_ls_errors, 0)
        self.assertFalse(self.bridge.should_exit_for_restart)

        self.client.fail_get = True
        for idx in range(MAX_CONSECUTIVE_LS_ERRORS - 1):
            self.bridge.poll_proactive(now=100.0 + idx * 10.0)
            self.assertEqual(self.bridge.consecutive_ls_errors, idx + 1)
            self.assertFalse(self.bridge.should_exit_for_restart)

        # Recovery resets counter
        self.client.fail_get = False
        self.bridge.poll_proactive(now=200.0)
        self.assertEqual(self.bridge.consecutive_ls_errors, 0)
        self.assertFalse(self.bridge.should_exit_for_restart)

        # Hitting threshold sets should_exit_for_restart
        self.client.fail_get = True
        for idx in range(MAX_CONSECUTIVE_LS_ERRORS):
            self.bridge.poll_proactive(now=300.0 + idx * 10.0)
        self.assertEqual(self.bridge.consecutive_ls_errors, MAX_CONSECUTIVE_LS_ERRORS)
        self.assertTrue(self.bridge.should_exit_for_restart)

        # main() exits with status 1 when should_exit_for_restart is True
        loop_dir = self.root / "watchdog_exit_state"
        fake_tg = mock.Mock()
        fake_tg.request.side_effect = [
            {"id": BOT_ID, "username": BOT_USERNAME},
            {"url": ""},
            True,
            True,
        ]
        fake_bridge = mock.Mock()
        fake_bridge.should_exit_for_restart = True
        fake_bridge.consecutive_ls_errors = MAX_CONSECUTIVE_LS_ERRORS
        fake_bridge._redact.side_effect = lambda s: s
        fake_client = mock.Mock(ls_address="127.0.0.1:4242", csrf_token="csrf-x")
        stderr_buf = io.StringIO()
        with (
            mock.patch("sys.argv", ["bridge.py", "--state", str(loop_dir)]),
            mock.patch("bridge.read_token", return_value=FAKE_TOKEN),
            mock.patch("bridge.AntigravityClient", return_value=fake_client),
            mock.patch("bridge.Telegram", return_value=fake_tg),
            mock.patch("bridge.Bridge", return_value=fake_bridge),
            mock.patch("sys.stderr", stderr_buf),
        ):
            with self.assertRaises(SystemExit) as ctx:
                main()
            self.assertEqual(ctx.exception.code, 1)
        self.assertIn("LS health watchdog triggered restart", stderr_buf.getvalue())

    def test_proactive_baseline_seeding_and_running_chat_completion(self):
        self.client.conversations["idle-1"] = {
            "conversation_id": "idle-1",
            "project_id": "proj-a",
            "title": "Old Idle",
            "run_state": "RUN_STATE_IDLE",
        }
        self.client.conversations["run-1"] = {
            "conversation_id": "run-1",
            "project_id": "proj-a",
            "title": "Active Chat",
            "run_state": "RUN_STATE_RUNNING",
        }
        write_transcript(
            self.brain_dir,
            "idle-1",
            [
                {"step_index": 1, "type": "USER_INPUT", "content": "old question"},
                {
                    "step_index": 2,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [{"name": "ask_question", "args": {"questions": [{"question": "Old?"}]}}],
                },
                {"step_index": 3, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "Old answer"},
            ],
        )
        write_transcript(
            self.brain_dir,
            "run-1",
            [
                {"step_index": 5, "type": "USER_INPUT", "content": "build it"},
                {
                    "step_index": 6,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [{"name": "ask_question", "args": {"questions": [{"question": "Already seen?"}]}}],
                },
            ],
        )

        # First run seeds baseline with zero alerts
        self.bridge.poll_proactive(now=100.0)
        self.bridge.drain_outbox()
        self.assertEqual(self.telegram.sent, [])
        self.assertEqual(self.store.setting("proactive_initialized"), "1")
        self.assertEqual(self.store.get_proactive_state("idle-1")["last_notified_user_step"], 1)
        self.assertEqual(self.store.get_proactive_state("idle-1")["notified_questions"], [2])
        self.assertEqual(self.store.get_proactive_state("run-1")["last_notified_user_step"], 4)
        self.assertEqual(self.store.get_proactive_state("run-1")["notified_questions"], [6])
        self.assertEqual(sorted(self.store.list_proactive_conversation_ids()), ["idle-1", "run-1"])

        # Throttle respects ACTIVE (2s) since run-1 is running
        self.bridge.poll_proactive(now=101.0)
        self.assertEqual(len(self.client.list_calls), 1)

        # run-1 completes with a bounded excerpt, preserving public links and redacting sensitive content.
        long_text = (
            f"Review [guide](https://github.com/example/docs?private=discard) and {FAKE_TOKEN} fake-csrf.\n"
            "Artifact /Users/sample/private/project.txt.\n"
            "<analysis>private draft</analysis>\n"
            + ("Build result " * 160)
            + "Tail that should be cut off"
        )
        write_transcript(
            self.brain_dir,
            "run-1",
            [
                {"step_index": 5, "type": "USER_INPUT", "content": "build it"},
                {"step_index": 6, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "Done intermediate", "tool_calls": [{"name": "run_command"}]},
                {"step_index": 7, "type": "PLANNER_RESPONSE", "status": "DONE", "content": long_text},
            ],
        )
        self.client.conversations["run-1"]["run_state"] = "RUN_STATE_IDLE"

        # First idle sighting starts settle window (no alert yet)
        self.bridge.poll_proactive(now=102.0)
        self.bridge.drain_outbox()
        self.assertEqual(self.telegram.sent, [])
        self.assertEqual(self.store.get_proactive_state("run-1")["last_run_state"], "RUN_STATE_RUNNING")

        # Still inside settle window (< 3.0s)
        self.bridge.poll_proactive(now=104.0)
        self.bridge.drain_outbox()
        self.assertEqual(self.telegram.sent, [])

        # Throttled at +1s after last active poll (interval is 2.0s)
        self.bridge.poll_proactive(now=105.0)
        self.bridge.drain_outbox()
        self.assertEqual(self.telegram.sent, [])

        # Past settle window (>= 3.0s) and poll interval (>= 2.0s) -> alert fires
        self.bridge.poll_proactive(now=106.0)
        self.bridge.drain_outbox()
        self.assertEqual(len(self.telegram.sent), 1)
        sent_text = self.telegram.sent[0]["text"]
        self.assertTrue(sent_text.startswith("✅ AlphaProj · Active Chat · Done\n\n"))
        self.assertLessEqual(len(sent_text), NOTIFICATION_LIMIT)
        self.assertIn("https://github.com/example/docs", sent_text)
        self.assertIn("[local path]", sent_text)
        self.assertNotIn("private=discard", sent_text)
        self.assertNotIn("/Users/sample", sent_text)
        self.assertNotIn("private draft", sent_text)
        self.assertNotIn("Tail that should be cut off", sent_text)
        self.assertTrue(sent_text.endswith("…\n\nSee the Antigravity chat for details."))
        self.assertNotIn("fake-csrf", sent_text)
        self.assertNotIn(FAKE_TOKEN, sent_text)
        self.assertEqual(self.store.get_proactive_state("run-1")["last_notified_user_step"], 5)

        # Duplicate polls emit nothing more (including idle-1 which was always idle)
        self.bridge.poll_proactive(now=115.0)
        self.bridge.drain_outbox()
        self.assertEqual(len(self.telegram.sent), 1)

        # Replying to proactive notification routes back to run-1
        self.store.set_setting("selected_conversation_id", "idle-1")
        self.send_msg(
            1,
            "nice job",
            reply_to_message={"from": {"id": BOT_ID}, "message_id": 100},
        )
        self.assertEqual(self.store.next_pending()["conversation_id"], "run-1")

    def test_proactive_excludes_child_and_uses_project_for_generic_title(self):
        self.client.conversations["root-chat"] = {
            "conversation_id": "root-chat",
            "project_id": "proj-a",
            "title": "Antigravity chat",
            "run_state": "RUN_STATE_RUNNING",
        }
        self.client.conversations["child-chat"] = {
            "conversation_id": "child-chat",
            "parent_conversation_id": "root-chat",
            "project_id": "proj-a",
            "title": "Subagent work",
            "run_state": "RUN_STATE_RUNNING",
        }
        self.bridge.poll_proactive(now=0.0)
        for conv_id, question in (("root-chat", "Top level?"), ("child-chat", "Child question?")):
            write_transcript(
                self.brain_dir,
                conv_id,
                [
                    {"step_index": 1, "type": "USER_INPUT", "content": "Work"},
                    {
                        "step_index": 2,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "tool_calls": [{"name": "ask_question", "args": {"questions": [{"question": question}]}}],
                    },
                ],
            )

        self.bridge.poll_proactive(now=2.0)
        self.bridge.drain_outbox()
        self.assertEqual(len(self.telegram.sent), 1)
        self.assertTrue(self.telegram.sent[0]["text"].startswith("❓ AlphaProj · Reply needed\n\nTop level?"))
        self.assertIsNone(self.store.get_proactive_state("child-chat"))

    def test_proactive_new_conversations_questions_and_dedup(self):
        self.bridge.poll_proactive(now=10.0)
        self.assertEqual(self.store.setting("proactive_initialized"), "1")

        # Brand-new idle chat seeds silently; brand-new running chat with ask_question alerts on next tick
        self.client.conversations["new-idle"] = {
            "conversation_id": "new-idle",
            "project_id": "proj-a",
            "title": "New Idle",
            "run_state": "RUN_STATE_IDLE",
        }
        write_transcript(
            self.brain_dir,
            "new-idle",
            [
                {"step_index": 1, "type": "USER_INPUT", "content": "hi"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "hello"},
            ],
        )
        self.client.conversations["new-run"] = {
            "conversation_id": "new-run",
            "project_id": "proj-a",
            "title": "New Running",
            "run_state": "RUN_STATE_RUNNING",
        }
        write_transcript(
            self.brain_dir,
            "new-run",
            [
                {"step_index": 1, "type": "USER_INPUT", "content": "start"},
                {
                    "step_index": 2,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [
                        {
                            "name": "ask_question",
                            "args": {"questions": [{"question": "Choose mode?", "options": ["Fast", "Safe"]}]},
                        }
                    ],
                },
            ],
        )

        # Idle poll interval (5s) discovers and seeds both
        self.bridge.poll_proactive(now=15.0)
        self.bridge.drain_outbox()
        self.assertEqual(self.telegram.sent, [])
        self.assertEqual(self.store.get_proactive_state("new-idle")["last_notified_user_step"], 1)
        self.assertEqual(self.store.get_proactive_state("new-run")["notified_questions"], [])

        # Next tick (2s active interval) emits ask_question without double question mark
        self.bridge.poll_proactive(now=17.0)
        self.bridge.drain_outbox()
        self.assertEqual(len(self.telegram.sent), 1)
        q_text = self.telegram.sent[0]["text"]
        self.assertTrue(q_text.startswith("❓ AlphaProj · New Running · Reply needed\n\nChoose mode?"))
        self.assertEqual(q_text.count("❓"), 1)
        self.assertIn("1) Fast", q_text)
        self.assertIn("2) Safe", q_text)
        self.assertEqual(self.store.get_proactive_state("new-run")["notified_questions"], [2])

        # Reply to proactive question routes back to new-run
        self.send_msg(
            1,
            "use Fast",
            reply_to_message={"from": {"id": BOT_ID}, "message_id": 100},
        )
        self.assertEqual(self.store.next_pending()["conversation_id"], "new-run")

        # Duplicate poll does not resend question 2
        self.bridge.poll_proactive(now=19.0)
        self.bridge.drain_outbox()
        self.assertEqual(len(self.telegram.sent), 1)

        # Question triggered during cron/wakeup (user_step <= last_notified_user_step) still fires while running
        self.store.upsert_proactive_state(
            "new-run",
            last_run_state="RUN_STATE_IDLE",
            last_user_step=1,
            last_notified_user_step=1,
            last_notified_step=2,
            notified_questions=[2],
        )
        write_transcript(
            self.brain_dir,
            "new-run",
            [
                {"step_index": 1, "type": "USER_INPUT", "content": "start"},
                {
                    "step_index": 2,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [{"name": "ask_question", "args": {"questions": [{"question": "Q1?"}]}}],
                },
                {
                    "step_index": 3,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [{"name": "ask_question", "args": {"questions": [{"question": "Wakeup Q2?"}]}}],
                },
            ],
        )
        # Clear active inbox row so proactive question check is allowed
        self.store.mark_answered(self.store.next_pending()["id"], {"user_step_index": 1})
        self.bridge.poll_proactive(now=25.0)
        self.bridge.drain_outbox()
        self.assertEqual(len(self.telegram.sent), 2)
        self.assertIn("Wakeup Q2?", self.telegram.sent[1]["text"])

        # Question already notified via inbox is suppressed
        inbox_id = self.store.enqueue_inbox(OWNER_ID, OWNER_ID, 200, "new-run", "tg msg")
        self.store.mark_delivered(inbox_id, 3, evidence={"notified_questions": [4]})
        self.store.mark_answered(inbox_id, {"user_step_index": 1})
        write_transcript(
            self.brain_dir,
            "new-run",
            [
                {"step_index": 1, "type": "USER_INPUT", "content": "start"},
                {
                    "step_index": 4,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [{"name": "ask_question", "args": {"questions": [{"question": "Inbox Q4?"}]}}],
                },
            ],
        )
        self.bridge.poll_proactive(now=30.0)
        self.bridge.drain_outbox()
        self.assertEqual(len(self.telegram.sent), 2)
        self.assertIn(4, self.store.get_proactive_state("new-run")["notified_questions"])

    def test_proactive_suppressions_cron_cancel_generic_running_schedule_and_inbox(self):
        self.client.conversations["c1"] = {
            "conversation_id": "c1",
            "project_id": "proj-a",
            "title": "Main",
            "run_state": "RUN_STATE_IDLE",
        }
        write_transcript(
            self.brain_dir,
            "c1",
            [
                {"step_index": 1, "type": "USER_INPUT", "content": "initial"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "init done"},
            ],
        )
        self.bridge.poll_proactive(now=0.0)

        # 1. Cron / SYSTEM_MESSAGE-only wakeup (no new USER_INPUT) is suppressed
        self.client.conversations["c1"]["run_state"] = "RUN_STATE_RUNNING"
        self.bridge.poll_proactive(now=5.0)
        write_transcript(
            self.brain_dir,
            "c1",
            [
                {"step_index": 1, "type": "USER_INPUT", "content": "initial"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "init done"},
                {"step_index": 3, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "cron tick output"},
            ],
        )
        self.client.conversations["c1"]["run_state"] = "RUN_STATE_IDLE"
        self.bridge.poll_proactive(now=7.0)
        self.bridge.poll_proactive(now=12.0)
        self.bridge.drain_outbox()
        self.assertEqual(self.telegram.sent, [])

        # 2. RUN_STATE_CANCELLING suppresses completion
        write_transcript(
            self.brain_dir,
            "c1",
            [
                {"step_index": 1, "type": "USER_INPUT", "content": "initial"},
                {"step_index": 4, "type": "USER_INPUT", "content": "cancel me"},
                {"step_index": 5, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "partial"},
            ],
        )
        self.client.conversations["c1"]["run_state"] = "RUN_STATE_RUNNING"
        self.bridge.poll_proactive(now=20.0)
        self.client.conversations["c1"]["run_state"] = "RUN_STATE_CANCELLING"
        self.bridge.poll_proactive(now=22.0)
        self.client.conversations["c1"]["run_state"] = "RUN_STATE_IDLE"
        self.bridge.poll_proactive(now=27.0)
        self.bridge.poll_proactive(now=32.0)
        self.bridge.drain_outbox()
        self.assertEqual(self.telegram.sent, [])

        # 3. Non-schedule GENERIC RUNNING suppresses premature completion, then fires when done
        write_transcript(
            self.brain_dir,
            "c1",
            [
                {"step_index": 6, "type": "USER_INPUT", "content": "run build"},
                {
                    "step_index": 7,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [{"name": "run_command", "args": {"command": "make"}}],
                },
                {"step_index": 8, "type": "GENERIC", "status": "RUNNING", "content": "running"},
                {"step_index": 9, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "Building..."},
            ],
        )
        self.client.conversations["c1"]["run_state"] = "RUN_STATE_IDLE"
        self.bridge.poll_proactive(now=40.0)
        self.bridge.poll_proactive(now=46.0)
        self.bridge.drain_outbox()
        self.assertEqual(self.telegram.sent, [])
        self.assertEqual(self.store.get_proactive_state("c1")["last_run_state"], "RUN_STATE_RUNNING")

        # Mixed schedule + run_command must also suppress
        write_transcript(
            self.brain_dir,
            "c1",
            [
                {"step_index": 6, "type": "USER_INPUT", "content": "run build"},
                {
                    "step_index": 7,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [{"name": "schedule"}, {"name": "run_command"}],
                },
                {"step_index": 8, "type": "GENERIC", "status": "RUNNING", "content": "running"},
                {"step_index": 9, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "Still busy"},
            ],
        )
        self.bridge.poll_proactive(now=50.0)
        self.bridge.drain_outbox()
        self.assertEqual(self.telegram.sent, [])

        # Standing schedule-only GENERIC RUNNING does NOT suppress completion!
        write_transcript(
            self.brain_dir,
            "c1",
            [
                {"step_index": 6, "type": "USER_INPUT", "content": "run build"},
                {
                    "step_index": 7,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [{"name": "schedule", "args": {"cron": "0 * * * *"}}],
                },
                {"step_index": 8, "type": "GENERIC", "status": "RUNNING", "content": "cron daemon"},
                {"step_index": 9, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "Build complete"},
            ],
        )
        self.bridge.poll_proactive(now=52.0)  # starts settle window
        self.bridge.drain_outbox()
        self.assertEqual(self.telegram.sent, [])
        self.bridge.poll_proactive(now=56.0)  # settled (>= 3s)
        self.bridge.drain_outbox()
        self.assertEqual(len(self.telegram.sent), 1)
        self.assertIn("Build complete", self.telegram.sent[0]["text"])

        # 4. Telegram-originated inbox-answered turn is suppressed
        inbox_id = self.store.enqueue_inbox(OWNER_ID, OWNER_ID, 300, "c1", "tg task")
        self.store.mark_delivered(inbox_id, 9)
        self.store.mark_answered(inbox_id, {"user_step_index": 10})
        write_transcript(
            self.brain_dir,
            "c1",
            [
                {"step_index": 10, "type": "USER_INPUT", "content": "tg task"},
                {"step_index": 11, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "tg reply"},
            ],
        )
        self.client.conversations["c1"]["run_state"] = "RUN_STATE_IDLE"
        self.bridge.poll_proactive(now=70.0)
        self.bridge.poll_proactive(now=80.0)
        self.bridge.drain_outbox()
        self.assertEqual(len(self.telegram.sent), 1)
        self.assertEqual(self.store.get_proactive_state("c1")["last_notified_user_step"], 10)

        # Follow-up desktop turn (step 12) STILL alerts
        write_transcript(
            self.brain_dir,
            "c1",
            [
                {"step_index": 10, "type": "USER_INPUT", "content": "tg task"},
                {"step_index": 11, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "tg reply"},
                {"step_index": 12, "type": "USER_INPUT", "content": "desktop followup"},
                {"step_index": 13, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "desktop done"},
            ],
        )
        self.bridge.poll_proactive(now=90.0)
        self.bridge.poll_proactive(now=94.0)
        self.bridge.drain_outbox()
        self.assertEqual(len(self.telegram.sent), 2)
        self.assertIn("desktop done", self.telegram.sent[1]["text"])

    def test_notify_command_and_store_guards(self):
        self.send_msg(1, "/notify")
        self.bridge.drain_outbox()
        self.assertEqual(self.telegram.sent[-1]["text"], "Task notifications are on.")

        self.send_msg(2, "/notify off")
        self.bridge.drain_outbox()
        self.assertEqual(self.telegram.sent[-1]["text"], "Task notifications are off.")
        self.assertEqual(self.store.setting("proactive_enabled"), "0")
        self.bridge.poll_proactive(now=10.0)
        self.assertEqual(self.client.list_calls, [])

        self.send_msg(3, "/notify")
        self.bridge.drain_outbox()
        self.assertEqual(self.telegram.sent[-1]["text"], "Task notifications are off.")

        self.send_msg(4, "/notify on")
        self.bridge.drain_outbox()
        self.assertEqual(self.telegram.sent[-1]["text"], "Task notifications are on.")
        self.assertEqual(self.store.setting("proactive_enabled"), "1")
        self.assertIsNone(self.bridge._last_proactive_poll)

        self.send_msg(5, "/notify maybe")
        self.bridge.drain_outbox()
        self.assertIn("/notify on", self.telegram.sent[-1]["text"])
        self.assertIn("/notify off", self.telegram.sent[-1]["text"])

        # Malformed JSON and bool guards in store proactive helpers
        self.store.db.execute(
            """
            INSERT INTO proactive_state(
                conversation_id, last_run_state, last_user_step,
                last_notified_user_step, last_notified_step, notified_questions, updated_at
            ) VALUES ('c-bad', 'RUN_STATE_IDLE', 1, 1, 1, '{bad', 0)
            """
        )
        self.assertEqual(self.store.get_proactive_state("c-bad")["notified_questions"], [])
        self.store.upsert_proactive_state("c-bool", notified_questions=[True, False, 3, 3, 1])
        self.assertEqual(self.store.get_proactive_state("c-bool")["notified_questions"], [1, 3])
        inbox_id = self.store.enqueue_inbox(OWNER_ID, OWNER_ID, 400, "c-bool", "x")
        self.store.mark_answered(inbox_id, {"user_step_index": True, "notified_questions": [True]})
        self.assertFalse(self.store.has_active_or_answered_inbox_for_user_step("c-bool", 1))
        self.assertFalse(self.store.has_inbox_question_notified("c-bool", 1))
        self.assertEqual(PROACTIVE_POLL_INTERVAL_ACTIVE_SECONDS, 2.0)
        self.assertEqual(PROACTIVE_POLL_INTERVAL_IDLE_SECONDS, 5.0)
        self.assertEqual(PROACTIVE_IDLE_SETTLE_SECONDS, 3.0)

    def test_parent_death_watcher_fires_callback_when_stderr_breaks(self):
        fired = threading.Event()
        state = {"ppid": 555555}
        broken_stderr = mock.Mock()
        broken_stderr.write.side_effect = BrokenPipeError("broken pipe")
        with (
            mock.patch("bridge.select.kqueue", side_effect=OSError("no kqueue")),
            mock.patch("sys.stderr", broken_stderr),
        ):
            watcher = ParentDeathWatcher(fired.set, ppid_fn=lambda: state["ppid"], poll_interval=0.02)
            watcher.start()
            state["ppid"] = 1
            self.assertTrue(fired.wait(timeout=1.5))
            watcher.stop()

    def test_queued_new_and_newer_inflight_inbox_do_not_suppress_proactive(self):
        self.client.conversations["c1"] = {
            "conversation_id": "c1",
            "project_id": "proj-a",
            "title": "DesktopChat",
            "run_state": "RUN_STATE_RUNNING",
        }
        write_transcript(
            self.brain_dir,
            "c1",
            [{"step_index": 1, "type": "USER_INPUT", "content": "init"}],
        )
        self.bridge.poll_proactive(now=0.0)

        # Queued 'new' inbox row must NOT suppress question or completion
        new_id = self.store.enqueue_inbox(OWNER_ID, OWNER_ID, 10, "c1", "queued tg")
        write_transcript(
            self.brain_dir,
            "c1",
            [
                {"step_index": 1, "type": "USER_INPUT", "content": "init"},
                {"step_index": 2, "type": "USER_INPUT", "content": "desktop task"},
                {
                    "step_index": 3,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [{"name": "ask_question", "args": {"questions": [{"question": "Desktop Q?"}]}}],
                },
            ],
        )
        self.bridge.poll_proactive(now=3.0)
        self.bridge.drain_outbox()
        self.assertEqual(len(self.telegram.sent), 1)
        self.assertIn("Desktop Q?", self.telegram.sent[0]["text"])

        # Promote to 'delivered' with baseline_step >= desktop user/question steps -> still must NOT suppress
        self.store.mark_delivered(new_id, baseline_step=5)
        write_transcript(
            self.brain_dir,
            "c1",
            [
                {"step_index": 1, "type": "USER_INPUT", "content": "init"},
                {"step_index": 2, "type": "USER_INPUT", "content": "desktop task"},
                {
                    "step_index": 3,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [{"name": "ask_question", "args": {"questions": [{"question": "Desktop Q?"}]}}],
                },
                {
                    "step_index": 4,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [{"name": "ask_question", "args": {"questions": [{"question": "Desktop Q4?"}]}}],
                },
            ],
        )
        self.bridge.poll_proactive(now=6.0)
        self.bridge.drain_outbox()
        self.assertEqual(len(self.telegram.sent), 2)
        self.assertIn("Desktop Q4?", self.telegram.sent[1]["text"])

        # Completion at step 2 with delivered baseline_step=5 must NOT suppress
        write_transcript(
            self.brain_dir,
            "c1",
            [
                {"step_index": 2, "type": "USER_INPUT", "content": "desktop task"},
                {"step_index": 5, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "desktop done"},
            ],
        )
        self.client.conversations["c1"]["run_state"] = "RUN_STATE_IDLE"
        self.bridge.poll_proactive(now=9.0)
        self.bridge.poll_proactive(now=13.0)
        self.bridge.drain_outbox()
        self.assertEqual(len(self.telegram.sent), 3)
        self.assertIn("desktop done", self.telegram.sent[2]["text"])

        # Close earlier delivered row so only owner_inbox owns step 6/7
        self.store.mark_failed(new_id, {"error": "closed_before_owner_test"})

        # Active delivered row with baseline_step < q_step suppresses WITHOUT marking notified_questions
        self.store.upsert_proactive_state(
            "c1",
            last_run_state="RUN_STATE_RUNNING",
            last_user_step=5,
            last_notified_user_step=5,
            last_notified_step=5,
            notified_questions=[],
        )
        owner_inbox = self.store.enqueue_inbox(OWNER_ID, OWNER_ID, 11, "c1", "tg active")
        self.store.mark_delivered(owner_inbox, baseline_step=5)
        write_transcript(
            self.brain_dir,
            "c1",
            [
                {"step_index": 6, "type": "USER_INPUT", "content": "tg active"},
                {
                    "step_index": 7,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [{"name": "ask_question", "args": {"questions": [{"question": "Owned Q7?"}]}}],
                },
            ],
        )
        self.client.conversations["c1"]["run_state"] = "RUN_STATE_RUNNING"
        self.bridge.poll_proactive(now=20.0)
        self.bridge.drain_outbox()
        self.assertEqual(len(self.telegram.sent), 3)
        self.assertNotIn(7, self.store.get_proactive_state("c1")["notified_questions"])
        self.assertTrue(self.store.has_inbox_owning_question("c1", 7))
        self.assertFalse(self.store.has_inbox_owning_question("c1", 5))
        self.assertTrue(self.store.has_active_or_answered_inbox_for_user_step("c1", 6))
        self.assertFalse(self.store.has_active_or_answered_inbox_for_user_step("c1", 5))

        # If owning inbox row fails without notifying Q7, proactive picks up Q7 on next poll
        self.store.mark_failed(owner_inbox, {"error": "unconfirmed"})
        self.bridge.poll_proactive(now=23.0)
        self.bridge.drain_outbox()
        self.assertEqual(len(self.telegram.sent), 4)
        self.assertIn("Owned Q7?", self.telegram.sent[3]["text"])
        self.assertIn(7, self.store.get_proactive_state("c1")["notified_questions"])

    def test_truncated_nonempty_tool_calls_detects_hidden_ask_question(self):
        conv_id = "conv-trunc-multi"
        write_transcript(
            self.brain_dir,
            conv_id,
            [
                {"step_index": 1, "type": "USER_INPUT", "content": "go"},
                {
                    "step_index": 2,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [{"name": "read_file", "args": {"Path": "/tmp/a"}}],
                    "truncated_fields": ["tool_calls"],
                },
            ],
            full_steps=[
                {
                    "step_index": 2,
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "tool_calls": [
                        {"name": "read_file", "args": {"Path": "/tmp/a"}},
                        {"name": "ask_question", "args": {"questions": [{"question": "Hidden Q?"}]}},
                    ],
                }
            ],
        )
        baseline = self.client.proactive_baseline(conv_id)
        self.assertEqual(baseline["question_steps"], [2])

        status, payload = self.client.inspect_proactive_turn(conv_id, "RUN_STATE_RUNNING")
        self.assertEqual(status, "question")
        self.assertEqual(payload["step_index"], 2)
        self.assertIn("Hidden Q?", payload["text"])

        r_status, r_payload = self.client.extract_turn_reply(conv_id, 0, "go", "RUN_STATE_RUNNING")
        self.assertEqual(r_status, "question")
        self.assertEqual(r_payload["step_index"], 2)
        self.assertIn("Hidden Q?", r_payload["text"])

    def test_poll_proactive_skips_redundant_writes_and_reads_when_idle(self):
        self.client.conversations["idle-a"] = {
            "conversation_id": "idle-a",
            "project_id": "proj-a",
            "title": "Quiet",
            "run_state": "RUN_STATE_IDLE",
            "update_time": "2026-12-19T01:00:00Z",
        }
        write_transcript(
            self.brain_dir,
            "idle-a",
            [
                {"step_index": 1, "type": "USER_INPUT", "content": "hi"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "hey"},
            ],
        )
        self.bridge.poll_proactive(now=0.0)

        with (
            mock.patch.object(self.store, "upsert_route", wraps=self.store.upsert_route) as route_spy,
            mock.patch.object(
                self.store, "upsert_proactive_state", wraps=self.store.upsert_proactive_state
            ) as state_spy,
            mock.patch.object(
                self.client, "inspect_proactive_turn", wraps=self.client.inspect_proactive_turn
            ) as inspect_spy,
        ):
            self.bridge.poll_proactive(now=10.0)
            self.bridge.poll_proactive(now=20.0)
            self.assertEqual(route_spy.call_count, 0)
            self.assertEqual(state_spy.call_count, 0)
            self.assertEqual(inspect_spy.call_count, 0)

        # Title change updates route only, without writing proactive_state or re-inspecting transcript
        self.client.conversations["idle-a"]["title"] = "Renamed"
        with (
            mock.patch.object(self.store, "upsert_route", wraps=self.store.upsert_route) as route_spy,
            mock.patch.object(
                self.store, "upsert_proactive_state", wraps=self.store.upsert_proactive_state
            ) as state_spy,
        ):
            self.bridge.poll_proactive(now=30.0)
            self.assertEqual(route_spy.call_count, 1)
            self.assertEqual(state_spy.call_count, 0)

    def test_ls_watchdog_caps_one_error_per_tick_and_recovers(self):
        for i in range(6):
            cid = f"c-{i}"
            self.client.conversations[cid] = {
                "conversation_id": cid,
                "project_id": "proj-a",
                "title": f"Chat {i}",
                "run_state": "RUN_STATE_RUNNING",
            }
            iid = self.store.enqueue_inbox(OWNER_ID, OWNER_ID, 500 + i, cid, f"task {i}")
            self.store.mark_delivered(iid, 0)

        self.store.set_setting("proactive_enabled", "1")
        self.client.fail_get = True
        self.bridge._last_proactive_poll = None
        self.bridge.tick()
        self.assertEqual(self.bridge.consecutive_ls_errors, 1)
        self.assertFalse(self.bridge.should_exit_for_restart)

        for tick_idx in range(MAX_CONSECUTIVE_LS_ERRORS - 1):
            self.bridge._last_proactive_poll = None
            self.bridge.tick()
            self.assertEqual(self.bridge.consecutive_ls_errors, tick_idx + 2)
        self.assertTrue(self.bridge.should_exit_for_restart)

        # Recovery resets both consecutive_ls_errors AND should_exit_for_restart
        self.client.fail_get = False
        self.bridge._last_proactive_poll = None
        self.bridge.tick()
        self.assertEqual(self.bridge.consecutive_ls_errors, 0)
        self.assertFalse(self.bridge.should_exit_for_restart)

    def test_cancelling_first_seen_without_prior_running_suppresses_false_completion(self):
        self.client.conversations["c-cancel"] = {
            "conversation_id": "c-cancel",
            "project_id": "proj-a",
            "title": "CancelChat",
            "run_state": "RUN_STATE_IDLE",
        }
        write_transcript(
            self.brain_dir,
            "c-cancel",
            [
                {"step_index": 1, "type": "USER_INPUT", "content": "old"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "old reply"},
            ],
        )
        self.bridge.poll_proactive(now=0.0)

        # Jump straight to RUN_STATE_CANCELLING on a brand-new step 3 (RUNNING was never observed)
        write_transcript(
            self.brain_dir,
            "c-cancel",
            [
                {"step_index": 1, "type": "USER_INPUT", "content": "old"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "old reply"},
                {"step_index": 3, "type": "USER_INPUT", "content": "cancel directly"},
                {"step_index": 4, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "partial cancelled"},
            ],
        )
        self.client.conversations["c-cancel"]["run_state"] = "RUN_STATE_CANCELLING"
        self.bridge.poll_proactive(now=6.0)
        st = self.store.get_proactive_state("c-cancel")
        self.assertEqual(st["last_run_state"], "RUN_STATE_CANCELLING")
        self.assertEqual(st["last_notified_user_step"], 3)

        self.client.conversations["c-cancel"]["run_state"] = "RUN_STATE_IDLE"
        self.bridge.poll_proactive(now=12.0)
        self.bridge.poll_proactive(now=20.0)
        self.bridge.drain_outbox()
        self.assertEqual(self.telegram.sent, [])

    def test_redaction_before_formatting_stderr_and_evidence(self):
        # 1. poll_replies redacts the body and drops a sensitive title before formatting
        conv_id = "c-redact"
        self.client.conversations[conv_id] = {
            "conversation_id": conv_id,
            "project_id": "proj-a",
            "title": "Title fake-csrf",
            "run_state": "RUN_STATE_IDLE",
        }
        inbox_id = self.store.enqueue_inbox(OWNER_ID, OWNER_ID, 600, conv_id, "redact me")
        self.store.mark_delivered(inbox_id, 0)
        pad = "Build verified. " * (REPLY_LIMIT // len("Build verified. "))
        secret_reply = f"First fake-csrf and {FAKE_TOKEN}.\n{pad}"
        write_transcript(
            self.brain_dir,
            conv_id,
            [
                {"step_index": 1, "type": "USER_INPUT", "content": "redact me"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "content": secret_reply},
            ],
        )
        self.bridge.poll_replies(now=100.0)
        self.bridge.drain_outbox()
        parts = [message["text"] for message in self.telegram.sent]
        self.assertGreater(len(parts), 1)
        reply = "".join(parts)
        self.assertTrue(reply.startswith("✅ AlphaProj · Done\n\n"))
        self.assertTrue(all(len(part.encode("utf-16-le")) // 2 <= REPLY_LIMIT for part in parts))
        self.assertIn("[redacted]", reply)
        self.assertNotIn("fake-csrf", reply)
        self.assertNotIn(FAKE_TOKEN, reply)

        # 2. process_deliveries redacts stderr on GetConversation error
        self.store.enqueue_inbox(OWNER_ID, OWNER_ID, 601, conv_id, "err stderr")
        stderr_buf = io.StringIO()
        with (
            mock.patch.object(
                self.client, "get_conversation", side_effect=AntigravityError("boom fake-csrf")
            ),
            mock.patch("sys.stderr", stderr_buf),
        ):
            self.assertFalse(self.bridge.process_deliveries())
        self.assertIn("[redacted]", stderr_buf.getvalue())
        self.assertNotIn("fake-csrf", stderr_buf.getvalue())

        # 3. Process failures store a category. Successful receipts redact known secrets.
        self.client.fail_send = f"send failed fake-csrf {FAKE_TOKEN}"
        self.client.fail_send_uncertain = True
        self.assertFalse(self.bridge.process_deliveries())
        ev_uncertain = self.store.db.execute(
            "SELECT evidence FROM inbox WHERE telegram_message_id=601"
        ).fetchone()["evidence"]
        self.assertEqual(json.loads(ev_uncertain), {"uncertain_send": "delivery_unconfirmed"})

        conv_fail = "c-fail-ev"
        self.client.conversations[conv_fail] = {
            "conversation_id": conv_fail,
            "project_id": "proj-a",
            "title": "FailEv",
            "run_state": "RUN_STATE_IDLE",
        }
        self.store.enqueue_inbox(OWNER_ID, OWNER_ID, 602, conv_fail, "fail ev")
        self.client.fail_send_uncertain = False
        self.assertFalse(self.bridge.process_deliveries())
        ev_failed = self.store.db.execute(
            "SELECT evidence FROM inbox WHERE telegram_message_id=602"
        ).fetchone()["evidence"]
        self.assertEqual(json.loads(ev_failed), {"error": "send_failed"})

        conv_rcpt = "c-rcpt-ev"
        self.client.conversations[conv_rcpt] = {
            "conversation_id": conv_rcpt,
            "project_id": "proj-a",
            "title": "RcptEv",
            "run_state": "RUN_STATE_IDLE",
        }
        self.store.enqueue_inbox(OWNER_ID, OWNER_ID, 603, conv_rcpt, "rcpt ev")
        self.client.fail_send = None
        with mock.patch.object(
            self.client,
            "send_message_as_user",
            return_value={"note": f"ok fake-csrf {FAKE_TOKEN}", "nested": [f"x {FAKE_TOKEN}"]},
        ):
            self.assertTrue(self.bridge.process_deliveries())
        ev_rcpt = self.store.db.execute(
            "SELECT evidence FROM inbox WHERE telegram_message_id=603"
        ).fetchone()["evidence"]
        self.assertNotIn("fake-csrf", ev_rcpt)
        self.assertNotIn(FAKE_TOKEN, ev_rcpt)
        self.assertIn("[redacted]", ev_rcpt)

    def test_whitespace_sidecar_project_id_loopback_redirect_and_path_traversal(self):
        write_project_json(self.projects_dir, "p1", "MainProj")
        write_project_json(self.projects_dir, "p-side", "SideProj", sidecar=True)

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                if self.path.endswith("/GetConversation"):
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1:9/steal")
                    self.end_headers()
                    return
                resp = {
                    "conversations": [
                        {
                            "id": "  side-ws  ",
                            "metadata": {"projectId": "  p-side  "},
                            "annotations": {"title": "Hidden"},
                            "state": {"runState": "RUN_STATE_IDLE"},
                        },
                        {
                            "id": "  ok-1  ",
                            "metadata": {"projectId": "p1"},
                            "annotations": {"title": "Visible"},
                            "state": {"runState": "RUN_STATE_IDLE"},
                        },
                    ]
                }
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(resp).encode("utf-8"))

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        client = AntigravityClient(
            ls_address=f"127.0.0.1:{server.server_address[1]}",
            csrf_token="csrf-secret-999",
            projects_dir=self.projects_dir,
            brain_dir=self.brain_dir,
        )
        convs = client.list_conversations()
        self.assertEqual([c["conversation_id"] for c in convs], ["ok-1"])

        # Redirect is blocked cleanly
        with self.assertRaises(AntigravityError) as ctx:
            client.get_conversation("any")
        self.assertEqual(ctx.exception.status_code, 302)
        self.assertIn("Redirect blocked", str(ctx.exception))

        # Non-loopback, credentialed, and path-bearing ls_address rejected
        for bad_addr in (
            "example.com:4242",
            "http://10.0.0.1:4242",
            "http://user:pass@127.0.0.1:4242",
            "http://127.0.0.1:4242/extra",
        ):
            bad_client = AntigravityClient(ls_address=bad_addr, csrf_token="csrf-secret-999")
            with self.assertRaises(AntigravityError):
                bad_client._base_url()

        # Path traversal & invalid conversation_id rejected in _transcript_dir and send_message_as_user
        for bad_id in ("../escape", "a/b", "a\\b", "..", ".", "bad\x00id", " padded "):
            with self.assertRaises(AntigravityError):
                client._transcript_dir(bad_id)
        with self.assertRaises(AntigravityError):
            client.send_message_as_user("--flag", "hello")

        # Symlink escaping brain_dir is rejected
        outside = self.root / "outside_logs"
        outside.mkdir()
        link = self.brain_dir / "sym-conv"
        link.symlink_to(outside)
        with self.assertRaises(AntigravityError):
            client._transcript_dir("sym-conv")

        # agentapi failure text excludes subprocess output entirely.
        long_err = ("x" * 245) + "csrf-secret-999"
        with mock.patch(
            "antigravity_client.subprocess.run",
            return_value=mock.Mock(returncode=1, stdout="", stderr=long_err),
        ):
            with self.assertRaises(AntigravityError) as ctx:
                client.send_message_as_user("conv-ok", "hello")
            self.assertEqual(str(ctx.exception), "agentapi exited with status 1")


if __name__ == "__main__":
    unittest.main()
