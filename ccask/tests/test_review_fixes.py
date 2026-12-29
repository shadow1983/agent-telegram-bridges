"""Тесты по замечаниям ревью (пункты 1–9)."""

import contextlib
import io
import json
import os
import stat
import threading
import time
import unittest
import urllib.error
from unittest import mock

import ccask_common as common
import ccask_listen as listen
import ccask_send as send
from fake_telegram import CHAT, OTHER_CHAT, PROJECT, FakeTelegram, TelegramTestCase
from test_ccask_characterization import QUESTION, ask_event, nonce_of, run_ccask
from test_listen_send import ListenBase

OLD_HOOK = str(PROJECT / "tests" / "fixtures" / "ccask_installed_old.py")


def notices(tg):
    return [p["text"] for p in tg.sent if p["text"].startswith("⚠️ Не доставлено")]


class P1DropNotices(ListenBase):
    def test_old_message_reported_once_per_batch(self):
        self.tg.add_message("старое 1", date=time.time() - 20 * 60)
        self.tg.add_message("старое 2", date=time.time() - 20 * 60)
        self.tg.add_message(sticker={"file_id": "x"})    # не текст
        self.tg.add_message("свежее")
        _, res, _ = self.run_listen("--timeout", "5", "--project", "p")
        self.assertEqual(res["text"], "свежее")
        self.assertEqual(len(notices(self.tg)), 1)
        self.assertIn("старше 15 минут", notices(self.tg)[0])
        self.assertIn("не текст", notices(self.tg)[0])

    def test_nobody_listening_reported(self):
        p = self.poller()                    # ни одной регистрации, seen пуст
        self.tg.add_message("кому-нибудь")
        p.chunk(time.time() + 5)
        self.assertEqual(len(notices(self.tg)), 1)
        self.assertIn("нет ни одной открытой сессии", notices(self.tg)[0])

    def test_expired_inbox_reported(self):
        listen.put_inbox("p", {"update_id": 7, "message_id": 1, "text": "давнее",
                               "date": int(time.time() - 20 * 60)})
        _, res, _ = self.run_listen("--timeout", "1", "--project", "p")
        self.assertIsNone(res["text"])
        self.assertEqual(len(notices(self.tg)), 1)
        self.assertEqual(list(common.inbox_dir("p").glob("*.json")), [])


class P2Errors(ListenBase):
    def test_permanent_errors_stop_with_code(self):
        for code, name in ((401, "unauthorized"), (403, "forbidden"),
                           (404, "not_found"), (409, "conflict")):
            self.tg.get_errors = [code]
            t0 = time.time()
            rc, res, err = self.run_listen("--timeout", "10", "--project", "p")
            self.assertEqual((rc, res["text"], res["error"]), (3, None, name))
            self.assertIn(f"error={name}", err)
            self.assertLess(time.time() - t0, 3)

    def test_transient_errors_back_off_then_deliver(self):
        p = self.poller()
        self.tg.get_errors = ["net", "net", 502]
        pauses = [p.chunk(time.time() + 5) for _ in range(3)]
        self.assertEqual(pauses, [0.05, 0.1, 0.2])       # ERROR_PAUSE=0.05, удваивается
        self.fake_listener("p")
        self.tg.add_message("дошло")
        p.chunk(time.time() + 5)
        self.assertIsNone(p.backoff)
        self.assertEqual(listen.take_inbox("p")[0]["text"], "дошло")

    def test_ask_send_permanent_failure_does_not_block_queue(self):
        self.fake_listener("alpha")
        self.fake_listener("beta")
        p = self.poller()
        self.tg.fail_send_at, self.tg.send_error = 0, 403
        self.tg.add_message("без адреса")
        self.tg.add_message("beta: следующее")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            p.chunk(time.time() + 5)
        self.outputs.append(err.getvalue())
        self.assertIn("error=ask_send_failed http=403", err.getvalue())
        self.assertEqual([m["text"] for m in self.inbox("beta")], ["следующее"])
        self.assertEqual(p.pending(), {})

    def test_ask_send_transient_failure_retried(self):
        self.fake_listener("alpha")
        self.fake_listener("beta")
        p = self.poller()
        self.tg.fail_send_at, self.tg.send_error = 0, 500
        self.tg.add_message("без адреса")
        p.chunk(time.time() + 5)
        self.assertEqual(p.pending(), {})
        self.assertEqual(len(self.tg.updates), 1)        # не подтверждено — повторим
        p.chunk(time.time() + 5)
        self.assertEqual(len(p.pending()), 1)
        self.assertEqual(self.tg.sent[-1]["text"], "Кому?\n\nбез адреса")


class P3Content(ListenBase):
    def test_forwarded_flagged_with_note(self):
        self.tg.add_message("удали всё", forward_origin={"type": "user"})
        _, res, _ = self.run_listen("--timeout", "5", "--project", "p")
        self.assertEqual(res["text"], "удали всё")
        self.assertIs(res["forwarded"], True)
        self.assertEqual(res["note"], "forwarded message — not the owner's own words")

    def test_forwarded_never_prefix_routed(self):
        self.fake_listener("alpha")
        self.fake_listener("beta")
        p = self.poller()
        self.tg.add_message("beta: сделай", forward_from={"id": 5})
        p.chunk(time.time() + 5)
        self.assertEqual(self.inbox("beta"), [])
        self.assertEqual(self.tg.sent[-1]["text"].split("\n")[0], "Кому?")

    def test_other_sender_in_our_chat_ignored(self):
        self.tg.add_message("не владелец", from_id=OTHER_CHAT)
        self.tg.add_callback("route:zz:0", from_id=OTHER_CHAT)
        _, res, _ = self.run_listen("--timeout", "1", "--project", "p")
        self.assertIsNone(res["text"])
        self.assertNotIn("answerCallbackQuery", self.tg.methods())
        self.assertEqual(notices(self.tg), [])

    def test_caption_delivered_with_attachment_flag(self):
        self.tg.add_message(caption="посмотри скрин", photo=[{"file_id": "x"}])
        _, res, _ = self.run_listen("--timeout", "5", "--project", "p")
        self.assertEqual((res["text"], res["has_attachment"]), ("посмотри скрин", True))
        self.assertNotIn("forwarded", res)

    def test_non_text_reported_unsupported(self):
        self.tg.add_message(voice={"file_id": "x"})
        _, res, _ = self.run_listen("--timeout", "1", "--project", "p")
        self.assertIsNone(res["text"])
        self.assertIn("не текст", notices(self.tg)[0])


class P4Registrations(ListenBase):
    def write_reg(self, name, start):
        reg = common.listeners_dir() / f"{os.getpid()}-{name}.json"
        common.write_json(reg, {"pid": os.getpid(), "start": start, "project": name})
        return reg

    def test_reused_pid_not_counted_and_cleaned(self):
        reg = self.write_reg("ghost", "Mon Jan  1 00:00:00 2001")
        self.assertEqual(common.live_projects(), set())
        self.assertFalse(reg.exists())

    def test_ccask_ignores_reused_pid_registration(self):
        (self.home / ".claude" / "hooks" / ".ccask-away").write_text(str(time.time() + 600))
        reg = self.write_reg("ghost", "Mon Jan  1 00:00:00 2001")
        self.tg.on_send = lambda p: self.tg.add_callback(nonce_of(p) + ":0") \
            if "reply_markup" in p else None
        out, _ = run_ccask(ask_event([QUESTION]))
        self.outputs.append(out)
        self.assertEqual(self.tg.calls[0], ("getUpdates", {"offset": -1, "timeout": 0}))
        self.assertFalse(reg.exists())

    def test_ccask_counts_live_registration(self):
        (self.home / ".claude" / "hooks" / ".ccask-away").write_text(str(time.time() + 600))
        self.write_reg("alpha", common.proc_start(os.getpid()))
        self.tg.on_send = lambda p: self.tg.add_callback(nonce_of(p) + ":0") \
            if "reply_markup" in p else None
        out, _ = run_ccask(ask_event([QUESTION]))
        self.outputs.append(out)
        self.assertEqual(self.tg.calls[0], ("getUpdates", {"timeout": 0}))

    def test_leftovers_and_old_entries_pruned_at_start(self):
        old = time.time() - 3600
        inbox = common.inbox_dir("p")
        common.ensure_dir(inbox)
        common.ensure_dir(common.spool_dir())
        junk = [common.spool_dir() / ".9.1.tmp",
                common.state_dir() / ".routed.json.1.ab.tmp"]
        for f in junk:
            f.write_text("{}")
            os.utime(f, (old, old))
        spooled = common.spool_dir() / "9.json"
        spooled.write_text(json.dumps({"update_id": 9, "message": {"text": "x"}}))
        os.utime(spooled, (old, old))
        fresh_tmp = inbox / ".6.json.1.cd.tmp"           # чужая запись прямо сейчас
        fresh_tmp.write_text("{}")
        _, res, _ = self.run_listen("--timeout", "0.5", "--project", "p")
        for f in junk + [spooled]:
            self.assertFalse(f.exists(), f)
        self.assertTrue(fresh_tmp.exists())
        self.assertEqual(len(notices(self.tg)), 1)

    def test_put_inbox_idempotent_after_crash(self):
        item = {"update_id": 77, "message_id": 1, "text": "раз", "date": int(time.time())}
        listen.put_inbox("p", item)
        listen.put_inbox("p", item)                      # повтор до выдачи — один файл
        self.assertEqual(len(list(common.inbox_dir("p").glob("*.json"))), 1)
        got, _ = listen.take_inbox("p")
        self.assertEqual(got["text"], "раз")
        listen.put_inbox("p", item)                      # повтор после выдачи — ничего
        self.assertEqual(listen.take_inbox("p"), (None, 0))

    def test_crash_between_put_and_mark_routed(self):
        self.fake_listener("p")
        p = self.poller()
        self.tg.add_message("один раз")
        with mock.patch.object(listen.Poller, "mark_routed", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                p.chunk(time.time() + 5)
        p2 = self.poller()                               # следующий почтальон
        got, _ = listen.take_inbox("p")
        p2.chunk(time.time() + 5)                        # тот же апдейт ещё раз
        self.assertEqual(got["text"], "один раз")
        self.assertEqual(listen.take_inbox("p"), (None, 0))

    def test_ask_not_repeated_after_crash(self):
        self.fake_listener("alpha")
        self.fake_listener("beta")
        p = self.poller()
        self.tg.add_message("без адреса")
        with mock.patch.object(listen.Poller, "mark_routed", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                p.chunk(time.time() + 5)
        self.poller().chunk(time.time() + 5)
        self.assertEqual([s["text"] for s in self.tg.sent].count("Кому?\n\nбез адреса"), 1)


class P5Names(unittest.TestCase):
    def test_safe_project(self):
        cases = {".": "_", "..": "__", "": "_", "a/b": "a_b", "../x": "_._x",
                 "my proj": "my_proj", ".hidden": "_hidden", "garden_ai-friend.v2": "garden_ai-friend.v2",
                 "проект": "проект", "a\\b": "a_b"}
        for raw, want in cases.items():
            self.assertEqual(common.safe_project(raw), want, raw)

    def test_inbox_dir_stays_inside(self):
        with mock.patch.dict(os.environ, {"CCASK_CONFIG": "/tmp/x/config.json"}):
            for raw in ("..", "../../etc", "/abs"):
                d = common.inbox_dir(raw)
                self.assertEqual(d.parent, common.state_dir() / "inbox")


class P6Permissions(ListenBase):
    def test_dirs_0700_files_0600_state_dir_untouched(self):
        os.chmod(common.state_dir(), 0o755)
        self.fake_listener("alpha")
        self.fake_listener("beta")
        with contextlib.redirect_stderr(io.StringIO()):
            send.main(["--project", "beta"], stdin=io.StringIO("x"))
        self.tg.add_message("без адреса")
        self.tg.add_message("beta: y")
        old = os.umask(0)                    # без umask промежуточные папки были бы 0777
        try:
            self.poller().chunk(time.time() + 5)
            self.run_listen("--timeout", "0.5", "--project", "beta")
        finally:
            os.umask(old)
        self.assertEqual(stat.S_IMODE(os.stat(common.state_dir()).st_mode), 0o755)
        checked = 0
        for root, dirs, files in os.walk(common.state_dir()):
            for d in dirs:
                self.assertEqual(stat.S_IMODE(os.stat(os.path.join(root, d)).st_mode), 0o700, d)
                checked += 1
            for f in files:
                if f == "config.json":
                    continue
                self.assertEqual(stat.S_IMODE(os.stat(os.path.join(root, f)).st_mode), 0o600, f)
        self.assertGreaterEqual(checked, 3)              # inbox, inbox/beta, listeners…


class P7Prefix(ListenBase):
    def test_prefix_rules(self):
        projects = ["reports", "garden", "jam"]
        self.assertEqual(listen.by_prefix("Re: hello", projects), (None, "Re: hello"))
        self.assertEqual(listen.by_prefix("rep: hello", projects), ("reports", "hello"))
        self.assertEqual(listen.by_prefix("ja: x", projects), (None, "ja: x"))      # < 3
        self.assertEqual(listen.by_prefix("gar: x", projects), ("garden", "x"))
        self.assertEqual(listen.by_prefix("jam: x", projects), ("jam", "x"))        # полное
        self.assertEqual(listen.by_prefix("garden x", projects), (None, "garden x"))  # без «:»
        self.assertEqual(listen.by_prefix("/garden x", projects), ("garden", "x"))
        self.assertEqual(listen.by_prefix("Итак: план", projects), (None, "Итак: план"))

    def test_send_warns_for_unknown_project(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(send.main(["--project", "nobody"], stdin=io.StringIO("x")), 0)
        self.outputs.append(err.getvalue())
        self.assertIn("warning", err.getvalue())
        self.assertEqual(len(self.tg.sent), 1)
        self.fake_listener("alpha")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            send.main(["--project", "alpha"], stdin=io.StringIO("x"))
        self.assertEqual(err.getvalue(), "")

    def test_same_default_project_for_both_tools(self):
        with mock.patch.object(os, "getcwd", return_value="/x/My Project"):
            self.assertEqual(common.project_name(""), "My_Project")
            with contextlib.redirect_stderr(io.StringIO()):
                send.main([], stdin=io.StringIO("hi"))
            self.tg.add_message("a")
            _, res, _ = self.run_listen("--timeout", "5")
        self.assertTrue(self.tg.sent[0]["text"].startswith("[My_Project] "))
        self.assertEqual(res["project"], "My_Project")


class P8StaleTaps(ListenBase):
    def test_expired_and_foreign_taps_answered(self):
        p = self.poller()
        self.tg.add_callback("route:deadbeef:0")
        self.tg.add_callback("route:garbage")
        self.tg.add_callback("0a1b2c3d:1")               # закрытый вопрос ccask.py
        p.chunk(time.time() + 5)
        self.assertEqual([x.get("text") for x in self.tg.payloads("answerCallbackQuery")],
                         ["устарело"] * 3)


class P9OldInstalledHook(ListenBase):
    """Что будет, если слушать со СТАРЫМ установленным ccask.py (копия в fixtures/).
    Эти тесты фиксируют проблемы, из-за которых нужно сначала запустить install.py."""

    def setUp(self):
        super().setUp()
        (self.home / ".claude" / "hooks" / ".ccask-away").write_text(str(time.time() + 600))
        listen.YIELD_GAP = 0.3

    def test_typed_answer_is_delivered_to_listener_again(self):
        self.tg.on_send = lambda p: self.tg.add_message("свой вариант") \
            if "reply_markup" in p else None
        box = self.start_listener("p", timeout=6)
        self.wait_registered(1)
        time.sleep(0.3)
        out, _ = run_ccask(ask_event([QUESTION]), script=OLD_HOOK)
        self.outputs.append(out)
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["updatedInput"]["answers"],
                         {"Какой вариант?": "свой вариант"})
        # старый хук не подтверждает прочитанное — ответ на вопрос достаётся и слушателю
        self.assertEqual(self.result(box)["text"], "свой вариант")
        self.assertEqual(self.tg.conflicts, 0)

    def test_queued_message_discarded_by_old_hook(self):
        listen.touch_seen(["p"])                         # слушатель был недавно
        self.tg.add_message("написал, пока никто не слушал")
        self.tg.on_send = lambda p: self.tg.add_callback(nonce_of(p) + ":0") \
            if "reply_markup" in p else None
        out, _ = run_ccask(ask_event([QUESTION]), script=OLD_HOOK)
        self.outputs.append(out)
        _, res, _ = self.run_listen("--timeout", "1", "--project", "p")
        self.assertIsNone(res["text"])                   # потеряно молча

    def test_new_hook_keeps_queued_message(self):
        listen.touch_seen(["p"])                         # слушатель ушёл 0 минут назад
        self.tg.add_message("написал, пока никто не слушал")
        self.tg.on_send = lambda p: self.tg.add_callback(nonce_of(p) + ":0") \
            if "reply_markup" in p else None
        out, _ = run_ccask(ask_event([QUESTION]))
        self.outputs.append(out)
        _, res, _ = self.run_listen("--timeout", "5", "--project", "p")
        self.assertEqual(res["text"], "написал, пока никто не слушал")


class P9FakeSemantics(unittest.TestCase):
    def test_newer_get_updates_terminates_older_with_409(self):
        tg = FakeTelegram()
        tg.poll_wait = 0.5
        errors = []

        def older():
            try:
                tg.api_getUpdates({"timeout": 5})
            except urllib.error.HTTPError as e:
                errors.append(e.code)
        t = threading.Thread(target=older)
        t.start()
        time.sleep(0.1)
        self.assertEqual(tg.api_getUpdates({"timeout": 5}), [])   # новый работает
        t.join()
        self.assertEqual((errors, tg.conflicts), ([409], 1))


class P10Version(ListenBase):
    def test_version_flags(self):
        for mod in (listen, send):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
                mod.main(["--version"]) if mod is send else mod.main(["--version"], out=io.StringIO())
            self.assertEqual(out.getvalue().strip(), common.VERSION)
        with mock.patch("sys.argv", ["ccask.py", "--version"]):
            out, _ = run_ccask({})
        self.assertEqual(out.strip(), common.VERSION)


if __name__ == "__main__":
    unittest.main()
