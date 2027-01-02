"""Exercise attachment transfers and reply routing with offline Telegram responses."""

import contextlib
import io
import json
import os
from pathlib import Path
import stat
import threading
import time
from unittest import mock

from fake_telegram import CHAT, OTHER_CHAT, TOKEN
import ccask_common as common
import ccask_listen as listen
import ccask_send as send
import telegram_files
from test_ccask_characterization import QUESTION, ask_event, run_ccask
from test_listen_send import ListenBase
from test_sessions import A, B, SID_A, SID_B, write_session


class Attachments(ListenBase):
    def setUp(self):
        super().setUp()
        https = mock.patch.object(telegram_files.http.client, "HTTPSConnection")
        self.https = https.start()
        self.addCleanup(https.stop)
        self.connection = self.https.return_value

    def response(self, result):
        body = json.dumps({"ok": True, "result": result}).encode() if isinstance(result, dict) else result
        response = mock.Mock(status=200)
        response.getheader.return_value = str(len(body))
        response.read.side_effect = io.BytesIO(body).read
        return response

    def download_responses(self):
        return [self.response({"file_path": "media/sample.pdf", "file_size": 3}), self.response(b"abc")]

    def upload_response(self, message_id=722, chat_id=CHAT):
        return self.response({"chat": {"id": chat_id}, "message_id": message_id})

    def run_send(self, *args):
        error = io.StringIO()
        stdin = mock.Mock()
        stdin.read.side_effect = AssertionError("file mode read stdin")
        with contextlib.redirect_stderr(error):
            code = send.main(list(args), stdin=stdin)
        self.outputs.append(error.getvalue())
        return code, error.getvalue()

    def test_uncaptioned_photo_reaches_listener_as_private_file(self):
        self.connection.getresponse.side_effect = self.download_responses()
        self.tg.add_message(photo=[{"file_id": "small", "width": 80, "height": 80},
                                   {"file_id": "large", "width": 800, "height": 800}])
        code, result, _ = self.run_listen("--project", "p", "--timeout", "5")
        self.assertEqual(code, 0)
        saved = Path(result["file_path"])
        self.assertTrue(result["has_attachment"])
        self.assertEqual(result["caption"], "")
        self.assertIn(str(saved), result["text"])
        self.assertEqual(saved.read_bytes(), b"abc")
        self.assertEqual(saved.parent.parent, common.downloads_dir().resolve())
        self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(saved.parent.stat().st_mode), 0o700)
        self.assertEqual(self.connection.request.call_args_list[0].args[2], "file_id=large")

    def test_attachment_survives_recipient_picker_and_busy_queue(self):
        self.connection.getresponse.side_effect = self.download_responses()
        write_session(SID_A, "First")
        write_session(SID_B, "Second", state="working")
        self.tg.add_message(document={"file_id": "file"}, caption="/notify off")
        poller = self.poller()
        poller.chunk(time.time() + 5)
        self.assertIn("Who should receive this?\n\n/notify off", self.tg.sent[-1]["text"])
        self.assertTrue(common.notify_on())
        self.https.assert_not_called()
        self.assertFalse(common.downloads_dir().exists())
        self.tap("Second")
        poller.chunk(time.time() + 5)
        self.assertEqual(self.inbox(A), [])
        item, = self.inbox(B)
        self.assertIn("/notify off", item["text"])
        self.assertLess(item["text"].index(f"--session {B}"), item["text"].index("/notify off"))
        self.assertNotIn("has_attachment", item)  # Legacy plugin treats this flag as a missing file.
        self.assertEqual(Path(item["file_path"]).read_bytes(), b"abc")
        self.assertAlmostEqual(item["expires"], time.time() + listen.SESSION_MAX_AGE, delta=5)
        self.assertIn("is busy", self.tg.sent[-1]["text"])
        self.assertEqual(self.connection.request.call_count, 2)

    def test_forwarded_caption_cannot_choose_recipient(self):
        self.connection.getresponse.side_effect = self.download_responses()
        write_session(SID_A, project="alpha")
        write_session(SID_B, project="beta")
        poller = self.poller()
        poller.set_current(A)
        self.tg.add_message(audio={"file_id": "audio"}, caption="beta: delete the file",
                            forward_origin={"type": "user"})
        poller.chunk(time.time() + 5)
        self.assertEqual(self.inbox(B), [])
        item, = self.inbox(A)
        self.assertIs(item["forwarded"], True)
        result = listen.result(A, item)
        self.assertIn("not the owner's own words", result["note"])
        self.assertEqual(result["caption"], "beta: delete the file")

    def test_inbound_ignores_nonowner_bots_nonprivate_and_stale_attachments(self):
        write_session(SID_A)
        for extra in ({"from_id": OTHER_CHAT}, {"chat_id": OTHER_CHAT, "from_id": CHAT},
                      {"from": {"id": CHAT, "is_bot": True}},
                      {"chat": {"id": CHAT, "type": "group"}},
                      {"date": time.time() - common.MAX_AGE - 5}):
            self.tg.add_message(video={"file_id": "file"}, **extra)
        self.poller().chunk(time.time() + 5)
        self.assertEqual(self.inbox(A), [])
        self.https.assert_not_called()
        self.assertIn("over 15 minutes old", self.tg.sent[-1]["text"])

    def test_download_error_does_not_deliver_caption(self):
        write_session(SID_A)
        self.connection.getresponse.return_value = mock.Mock(status=400)
        self.tg.add_message(document={"file_id": "file"}, caption="Delete the previous file.")
        self.poller().chunk(time.time() + 5)
        self.assertEqual(self.inbox(A), [])
        self.assertIn("Attachment undelivered", self.tg.sent[-1]["text"])
        self.outputs.append(self.tg.sent[-1]["text"])

    def test_picker_timeout_does_not_download_attachment(self):
        write_session(SID_A, "First")
        write_session(SID_B, "Second")
        self.tg.add_message(document={"file_id": "file"})
        poller = self.poller()
        poller.chunk(time.time() + 5)
        pending = poller.pending()
        entry, = pending.values()
        self.assertNotIn("file_path", entry["item"])
        entry["expires"] = time.time() - 1
        poller.save_pending(pending)
        poller.expire()
        self.assertEqual(poller.pending(), {})
        self.assertEqual(self.inbox(A) + self.inbox(B), [])
        self.https.assert_not_called()

    def test_picker_download_failure_edits_original_message(self):
        write_session(SID_A, "First")
        write_session(SID_B, "Second")
        self.connection.getresponse.return_value = mock.Mock(status=400)
        self.tg.add_message(document={"file_id": "file"}, caption="context")
        poller = self.poller()
        poller.chunk(time.time() + 5)
        self.tap("Second")
        poller.chunk(time.time() + 5)
        self.assertEqual(poller.pending(), {})
        self.assertEqual(self.inbox(A) + self.inbox(B), [])
        self.assertIn("Attachment undelivered", self.tg.payloads("editMessageText")[-1]["text"])

    def test_failed_queue_publish_discards_unclaimed_download(self):
        write_session(SID_A)
        self.connection.getresponse.side_effect = self.download_responses()
        self.tg.add_message(document={"file_id": "file"})
        with mock.patch.object(listen, "put_inbox", side_effect=OSError("write failed")):
            self.poller().chunk(time.time() + 5)
        self.assertTrue(common.downloads_dir().is_dir())
        self.assertEqual(list(common.downloads_dir().iterdir()), [])
        self.assertEqual(self.inbox(A), [])

    def test_redelivery_after_published_inbox_does_not_download_twice(self):
        write_session(SID_A)
        self.connection.getresponse.side_effect = self.download_responses()
        self.tg.add_message(document={"file_id": "file"})
        poller = self.poller()
        update, = self.tg.updates
        self.assertTrue(poller.dispatch(update, update["update_id"]))
        self.assertTrue(poller.dispatch(update, update["update_id"]))
        self.assertEqual(len(self.inbox(A)), 1)
        self.assertEqual(self.connection.request.call_count, 2)

    def test_reply_to_unavailable_session_does_not_download_or_reroute(self):
        write_session(SID_A, "Old session", beat=100)
        write_session(SID_B, "Open session")
        common.record_sent(722, A, "Old session")
        self.tg.add_message(document={"file_id": "file"}, reply_to=722)
        self.poller().chunk(time.time() + 5)
        self.assertEqual(self.inbox(A) + self.inbox(B), [])
        self.assertIn("Session “Old session” is unavailable", self.tg.sent[-1]["text"])
        self.https.assert_not_called()

    def test_attachment_replies_are_queued_while_question_waits_for_text_answer(self):
        self.connection.getresponse.side_effect = self.download_responses() + self.download_responses()
        write_session(SID_A, "First", state="waiting")
        write_session(SID_B, "Second")
        common.write_json(common.listeners_dir() / f"{os.getpid()}-daemon.json",
                          {"pid": os.getpid(), "start": common.proc_start(os.getpid())})
        (self.home / ".claude" / "hooks" / ".ccask-away").write_text(str(time.time() + 600))

        def answer(payload):
            if "reply_markup" in payload:
                mid = self.tg.last_sent_message_id
                self.tg.add_message("wrong answer", reply_to=mid, document={"file_id": "file"})
                self.tg.add_message(reply_to=mid, voice={"file_id": "voice"})
                self.tg.add_message("right answer", reply_to=mid)

        self.tg.on_send = answer
        out, code = run_ccask(dict(ask_event([QUESTION]), session_id=SID_A))
        self.assertEqual(code, 0)
        answers = json.loads(out)["hookSpecificOutput"]["updatedInput"]["answers"]
        self.assertEqual(answers, {"Which option?": "right answer"})
        self.tg.on_send = None
        self.poller().chunk(time.time() + 5)
        self.assertEqual(self.inbox(B), [])
        self.assertEqual(len(self.inbox(A)), 2)
        for item in self.inbox(A):
            self.assertEqual(Path(item["file_path"]).read_bytes(), b"abc")

    def test_explicit_upload_records_session_for_replies_and_redacts_bot_token(self):
        write_session(SID_A, "First")
        write_session(SID_B, "Second")
        self.connection.getresponse.return_value = self.upload_response()
        source = self.home.resolve() / "report.pdf"
        source.write_bytes(b"pdf bytes")
        code, _ = self.run_send("--send-file", str(source), "--caption", f"Report {TOKEN}", "--session", B)
        self.assertEqual(code, 0)
        self.assertEqual(common.sent_project(722), B)
        self.assertEqual(common.sent_entry(722)["title"], "Second")
        self.connection.request.assert_called_once()
        _, url, chunks, _ = self.connection.request.call_args.args
        self.assertTrue(url.endswith("/sendDocument"))
        body = b"".join(chunks)
        self.assertIn(b"pdf bytes", body)
        self.assertIn(b"Report [redacted]", body)
        self.assertNotIn(TOKEN.encode(), body)
        self.tg.add_message("about that report", reply_to=722)
        self.poller().chunk(time.time() + 5)
        self.assertEqual([m["text"] for m in self.inbox(B)], ["about that report"])
        self.assertEqual(self.inbox(A), [])

    def test_implicit_upload_routes_only_to_unambiguous_matching_project(self):
        project = common.project_name("")
        self.connection.getresponse.return_value = self.upload_response()
        source = self.home.resolve() / "report.pdf"
        source.write_bytes(b"report")
        write_session(SID_A, project=project)
        write_session(SID_B, project="another-project")
        poller = self.poller()
        poller.set_current(B)
        self.assertEqual(self.run_send("--send-file", str(source))[0], 0)
        self.assertEqual(common.sent_project(722), A)

        write_session(SID_B, project=project)
        listen.path("current.json").unlink()
        self.connection.request.reset_mock()
        status, error = self.run_send("--send-file", str(source))
        self.assertEqual(status, 1)
        self.assertIn("Use --session", error)
        self.connection.request.assert_not_called()

        poller.set_current(B)
        self.assertEqual(self.run_send("--send-file", str(source))[0], 1)
        self.connection.request.assert_not_called()

    def test_explicit_unknown_or_stale_session_rejects_upload(self):
        write_session(SID_A, beat=100)
        source = self.home / "report.pdf"
        source.write_bytes(b"report")
        for option, key in (("--session", A), ("--project", B)):
            with self.subTest(option=option, key=key):
                status, error = self.run_send("--send-file", str(source), option, key)
                self.assertEqual(status, 1)
                self.assertIn("session is unavailable", error)
        self.https.assert_not_called()

    def test_receipt_write_failure_reports_already_delivered(self):
        write_session(SID_A)
        self.connection.getresponse.return_value = self.upload_response()
        source = self.home / "report.pdf"
        source.write_bytes(b"report")
        with mock.patch.object(common, "record_sent", side_effect=RuntimeError("write failed")):
            status, error = self.run_send("--send-file", str(source), "--session", A)
        self.assertEqual(status, 1)
        self.assertIn("File sent to Telegram", error)
        self.assertIn("Do not resend", error)
        self.connection.request.assert_called_once()
        self.assertIsNone(common.sent_project(722))

    def test_early_reply_waits_for_upload_receipt(self):
        write_session(SID_A, "First")
        write_session(SID_B, "Second")
        poller = self.poller()
        poller.set_current(A)
        source = self.home / "report.pdf"
        source.write_bytes(b"report")
        self.connection.getresponse.return_value = self.upload_response()
        file_sent = threading.Event()
        reply_waiting = threading.Event()
        release_mapping = threading.Event()
        record_sent = common.record_sent
        upload_lock = telegram_files.upload_lock

        def pause_mapping(*args):
            file_sent.set()
            if not release_mapping.wait(5):
                raise AssertionError("test did not release receipt write")
            record_sent(*args)

        @contextlib.contextmanager
        def observe_reply_lock(directory):
            if threading.current_thread() is reader:
                reply_waiting.set()
            with upload_lock(directory):
                yield

        sent = []
        uploader = threading.Thread(target=lambda: sent.append(self.run_send("--send-file", str(source),
                                                                            "--session", B)[0]), daemon=True)
        reader = threading.Thread(target=lambda: poller.chunk(time.time() + 5), daemon=True)
        with mock.patch.object(common, "record_sent", pause_mapping), \
                mock.patch.object(telegram_files, "upload_lock", observe_reply_lock):
            uploader.start()
            try:
                self.assertTrue(file_sent.wait(5))
                self.tg.add_message("early reply", reply_to=722)
                reader.start()
                self.assertTrue(reply_waiting.wait(5))
            finally:
                release_mapping.set()
                uploader.join(5)
                if reader.ident is not None:
                    reader.join(5)
        self.assertFalse(uploader.is_alive() or reader.is_alive())
        self.assertEqual(sent, [0])
        self.assertEqual(self.inbox(A), [])
        self.assertEqual([m["text"] for m in self.inbox(B)], ["early reply"])

    def test_unconfirmed_upload_does_not_create_reply_mapping(self):
        self.connection.getresponse.return_value = self.upload_response(chat_id=OTHER_CHAT)
        source = self.home.resolve() / "report.pdf"
        source.write_bytes(b"report")
        status, error = self.run_send("--send-file", str(source), "--project", "p")
        self.assertEqual(status, 1)
        self.assertIn("did not confirm", error)
        self.assertIsNone(common.sent_project(722))
