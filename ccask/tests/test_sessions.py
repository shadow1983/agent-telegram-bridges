"""Сессии с модом ccask-bridge: регистрации, маршрутизация, outbox, хук Stop."""

import contextlib
import io
import json
import os
import subprocess
import sys
import threading
import time
import unittest
import urllib.error
from unittest import mock

import ccask_common as common
import ccask_listen as listen
import ccask_send as send
from fake_telegram import CHAT, PROJECT, TOKEN, TelegramTestCase
from test_ccask_characterization import QUESTION, ask_event, nonce_of, run_ccask
from test_listen_send import ListenBase

SID_A = "aaaaaaaa-1111-2222-3333-444444444444"
SID_B = "bbbbbbbb-1111-2222-3333-444444444444"
A, B = "s-aaaaaaaa", "s-bbbbbbbb"


def write_session(sid, title="Чат", state="idle", beat=0, project="proj", **extra):
    """Регистрация, как её пишет мод; beat — сколько секунд назад была отметка."""
    now = time.time()
    f = common.sessions_dir() / f"{sid}.json"
    common.write_json(f, dict({
        "v": 1, "session_id": sid, "key": "s-" + sid[:8], "title": title, "cwd": f"/x/{project}",
        "project": project, "surface": None, "state": state, "state_since": now - 300,
        "heartbeat": now - beat, "tg_turn": False, "tg_turn_until": 0}, **extra))
    return f


class SessionFiles(TelegramTestCase):
    def test_live_and_stale(self):
        write_session(SID_A, "Б", beat=50)
        write_session(SID_B, "А", beat=70)
        found = common.sessions()
        self.assertEqual(list(found), [B, A])                # по названию
        self.assertEqual((found[A]["live"], found[B]["live"]), (True, False))

    def test_future_heartbeat_is_not_live(self):
        write_session(SID_A, beat=-50)
        f = write_session(SID_B, beat=-1000)
        found = common.sessions()
        self.assertEqual((found[A]["live"], found[B]["live"]), (True, False))
        os.utime(f, (time.time() - 25 * 3600,) * 2)
        self.assertEqual(set(common.sessions()), {A})        # возраст — по самому файлу

    def test_day_old_file_removed(self):
        f = write_session(SID_A, beat=25 * 3600)
        self.assertEqual(common.sessions(), {})
        self.assertFalse(f.exists())

    def test_broken_files_tolerated(self):
        folder = common.sessions_dir()
        common.write_json(folder / f"{SID_A}.json", {"heartbeat": time.time(), "cwd": "/x/dir"})
        common.write_json(folder / f"{SID_B}.json", {
            "key": 5, "title": ["x"], "cwd": 1, "project": None, "state": {}, "heartbeat": "now",
            "state_since": "вчера"})
        (folder / "cccccccc-1.json").write_text("не json")
        (folder / "dddddddd-1.json").write_text("[NaN]")
        (folder / "чужой.json").write_text("{}")
        found = common.sessions()
        self.assertEqual(set(found), {A, B, "s-cccccccc", "s-dddddddd"})
        self.assertEqual((found[A]["title"], found[A]["state"], found[A]["live"]),
                         (f"dir · {A}", "idle", True))
        self.assertEqual((found[B]["title"], found[B]["live"]), (B, False))

    def test_unknown_fields_ignored_and_kept(self):
        for value in ("cccc-1", None):
            f = write_session(SID_A, host_session_id=value, other={"x": 1})
            self.assertTrue(common.sessions()[A]["live"])
            self.assertEqual(common.read_json(f, {})["host_session_id"], value)

    def test_untitled_and_long_title(self):
        write_session(SID_A, title=None)
        write_session(SID_B, title="ы" * 500)
        found = common.sessions()
        self.assertEqual(found[A]["title"], f"proj · {A}")
        self.assertEqual(len(found[B]["title"]), common.TITLE_LIMIT)


class SessionRouting(ListenBase):
    def setUp(self):
        super().setUp()
        self.p = self.poller()
        patch = mock.patch.object(listen, "away_status", return_value="Режим: выкл")
        patch.start()
        self.addCleanup(patch.stop)

    def step(self):
        self.p.chunk(time.time() + 5)

    def say(self, text, **extra):
        before = len(self.tg.sent)
        self.tg.add_message(text, **extra)
        self.step()
        return [m["text"] for m in self.tg.sent[before:]]

    def edits(self):
        return [p["text"] for p in self.tg.payloads("editMessageText")]

    def texts(self, key):
        return [m["text"] for m in self.inbox(key)]

    # --- доставка ---
    def test_idle_single_session_gets_message_silently(self):
        write_session(SID_A)
        self.assertEqual(self.say("привет"), [])
        item = self.inbox(A)[0]
        self.assertEqual((item["text"], item["project"], item["message_id"]), ("привет", A, 1))
        self.assertAlmostEqual(item["expires"], time.time() + 6 * 3600, delta=5)
        self.assertEqual([f.stem for f in common.inbox_dir(A).glob("*.json")],
                         [str(item["update_id"])])

    def test_busy_session_queued_with_notice(self):
        for state, notice in (
                ("working", "⏳ «Отчёт» занята — передам, когда освободится."),
                ("waiting", "💬 «Отчёт» ждёт вашего ответа в приложении — передам сообщение "
                            "после этого.")):
            write_session(SID_A, "Отчёт", state)
            self.assertEqual(self.say(state), [notice])
        self.assertEqual(self.texts(A), ["working", "waiting"])

    def test_put_inbox_passes_silent(self):
        listen.put_inbox(A, {"update_id": 5, "text": "x", "silent": True})
        self.assertIs(self.inbox(A)[0]["silent"], True)

    def test_dead_current_not_delivered_even_if_other_is_single(self):
        write_session(SID_A, "Первая", beat=100)
        write_session(SID_B, "Вторая")
        self.p.set_current(A)
        self.assertEqual(self.say("кому?"), ["⚠️ Не доставлено: сессия «Первая» недоступна."])
        self.assertEqual(self.inbox(A) + self.inbox(B), [])

    def test_current_kept_while_registered_then_asks(self):
        f = write_session(SID_A, "Первая")
        write_session(SID_B, "Вторая")
        self.fake_listener("alpha")
        common.write_json(listen.path("current.json"),
                          {"project": A, "at": time.time() - 10 * 3600})
        self.assertEqual(self.say("раз"), [])                # 30 минут сессий не касаются
        self.assertEqual(self.texts(A), ["раз"])
        f.unlink()
        self.assertEqual(self.say("два"), ["Кому?\n\nдва"])
        self.assertEqual([b["text"] for b in self.last_buttons()], ["🟢 proj · Вторая", "alpha"])

    def test_no_live_session_is_nobody(self):
        write_session(SID_A, beat=100)
        self.assertEqual(self.say("эй"), ["⚠️ Не доставлено: нет ни одной открытой сессии."])

    def test_temporary_error_on_notice_retries(self):
        write_session(SID_A, "Первая", beat=100)
        self.p.set_current(A)
        self.tg.fail_send_at, self.tg.send_error = 0, 500
        self.say("эй")
        self.assertEqual(len(self.tg.updates), 1)
        self.step()
        self.assertEqual(len(self.tg.sent), 2)
        self.assertEqual(self.tg.updates, [])

    # --- реплай ---
    def test_reply_routes_to_session(self):
        write_session(SID_A)
        write_session(SID_B)
        self.p.set_current(A)
        common.record_sent(900, B, "Вторая")
        self.assertEqual(self.say("ответ", reply_to=900), [])
        self.assertEqual((self.texts(A), self.texts(B)), ([], ["ответ"]))
        self.assertEqual(self.current(), A)

    def test_reply_to_closed_session_uses_remembered_title(self):
        write_session(SID_A)
        common.record_sent(900, B, "Вторая")
        self.assertEqual(self.say("ответ", reply_to=900),
                         ["⚠️ Не доставлено: сессия «Вторая» недоступна."])
        self.assertEqual(self.inbox(A) + self.inbox(B), [])

    def test_unknown_reply_never_goes_to_current(self):
        write_session(SID_A, "Первая")
        write_session(SID_B, "Вторая")
        self.p.set_current(B)
        self.assertEqual(self.say("да, удаляй", reply_to=12345), ["Кому?\n\nда, удаляй"])
        self.assertEqual(self.inbox(A) + self.inbox(B), [])
        self.say("proj: x", reply_to=12345)                  # неоднозначно — тоже вопрос
        self.assertEqual(self.tg.sent[-1]["text"].split("\n")[0], "Кому?")
        self.say(f"{A}: явный адрес", reply_to=12345)
        self.assertEqual(self.texts(A), ["явный адрес"])
        (common.sessions_dir() / f"{SID_A}.json").unlink()
        for current in (B, None):                            # одна живая: выбрана и нет
            self.p.set_current(current)
            self.assertEqual(self.say("да", reply_to=12345), ["Кому?\n\nда"])
            self.assertEqual([b["text"] for b in self.last_buttons()], ["🟢 proj · Вторая"])
        self.assertEqual(self.inbox(B), [])
        self.say("proj: с адресом", reply_to=12345)
        self.assertEqual(self.say("без реплая"), [])
        self.assertEqual(self.texts(B), ["с адресом", "без реплая"])

    def mirror(self, sid=SID_A, kind="Stop"):
        away = self.home / ".claude" / "hooks" / ".ccask-away"
        away.write_text(str(time.time() + 600))
        run_ccask({"hook_event_name": kind, "session_id": sid, "cwd": "/x/my proj",
                   "last_assistant_message": "удалить?", "message": "удалить?",
                   "notification_type": "elicitation_dialog", "prompt_id": f"mirror-{len(self.tg.sent)}"})
        return 500 + len(self.tg.sent) - 1

    def test_reply_to_mirrored_message_reaches_its_session(self):
        write_session(SID_A, "Первая \ud83d".encode("utf-8", "ignore").decode())
        f = common.sessions_dir() / f"{SID_A}.json"
        f.write_text(json.dumps(dict(common.read_json(f, {}), title="Первая \ud83d")))
        write_session(SID_B, "Вторая")
        self.p.set_current(B)
        for kind in ("Stop", "Notification"):
            mid = self.mirror(kind=kind)
            self.assertEqual(common.sent_entry(mid)["title"], "Первая")
            self.assertEqual(self.say(kind, reply_to=mid), [])
        self.assertEqual((self.texts(A), self.texts(B)), (["Stop", "Notification"], []))
        self.assertEqual(os.stat(common.sent_map_path()).st_mode & 0o777, 0o600)

    def test_reply_to_mirror_without_mod(self):
        write_session(SID_B, "Вторая")
        write_session("cccccccc-1", "Третья")
        mid = self.mirror()                                  # регистрации нет, никто не слушает
        self.assertEqual(self.say("кому?", reply_to=mid), ["Кому?\n\nкому?"])
        self.fake_listener("my_proj")
        self.assertEqual(self.say("слушателю", reply_to=mid), [])
        self.assertEqual(self.texts("my_proj"), ["слушателю"])

    def test_reply_to_session_without_mod_not_given_to_the_only_other(self):
        write_session(SID_B, "Вторая")
        mid = self.mirror()
        for current in (None, B):
            if current:
                self.p.set_current(current)
            self.assertEqual(self.say("да, удаляй", reply_to=mid), ["Кому?\n\nда, удаляй"])
            self.assertEqual([b["text"] for b in self.last_buttons()], ["🟢 proj · Вторая"])
        self.assertEqual(self.inbox(B), [])
        self.say(f"{B}: явно", reply_to=mid)
        self.assertEqual(self.texts(B), ["явно"])

    def test_mirror_record_never_waits_or_fails(self):
        common.record_sent(1, "p")
        fd = common.open_lock(common.state_dir() / "sent.lock")
        self.assertTrue(common.try_lock(fd))
        t0 = time.time()
        mid = self.mirror()
        self.assertLess(time.time() - t0, 5)
        os.close(fd)
        self.assertEqual(common.sent_entry(mid), {})
        common.sent_map_path().write_text("[1")
        mid = self.mirror()
        self.assertEqual(common.sent_project(mid), "my_proj")

    # --- битые данные не роняют демона ---
    def test_surrogate_title_delivered(self):
        f = write_session(SID_A, "x", "working")
        f.write_text(json.dumps(dict(common.read_json(f, {}), title="Чат \ud83d")))
        self.assertEqual(self.say("привет"), ["⏳ «Чат» занята — передам, когда освободится."])
        self.assertEqual(self.inbox(A)[0]["session_title"], "Чат")

    def test_malformed_inbox_files(self):
        now = int(time.time())
        box = common.inbox_dir("p")
        for uid, item in ((1, []), (2, {"date": "вчера", "text": "x"}), (3, {"date": now}),
                          (4, {"date": now, "expires": "x", "text": "хорошее"})):
            common.write_json(box / f"{uid}.json", item)
        got, _ = listen.take_inbox("p")
        self.assertEqual(got["text"], "хорошее")
        for uid, item in ((5, []), (6, {"date": "вчера"}), (7, "x"),
                          (8, {"expires": now + 60, "date": "x", "text": "ждёт"})):
            common.write_json(box / f"{uid}.json", item)
        self.assertEqual(listen.tidy(), {"old"})
        self.assertEqual(self.texts("p"), ["ждёт"])

    def test_bad_update_skipped_and_next_delivered(self):
        write_session(SID_A)
        real, err = listen.put_inbox, io.StringIO()

        def put(target, item):
            if item["text"] == "секрет":
                raise ValueError(item["text"])
            real(target, item)
        self.tg.add_message("секрет")
        with mock.patch.object(listen, "put_inbox", put), contextlib.redirect_stderr(err):
            sent = self.say("следующее")
        self.assertEqual(self.texts(A), ["следующее"])
        self.assertEqual(self.tg.updates, [])
        self.assertEqual(sent, [
            "⚠️ Не доставлено: внутренняя ошибка бота, отправь ещё раз."])
        self.assertRegex(err.getvalue(), r"ValueError \(test_sessions\.py:\d+\)")
        self.assertNotIn("секрет", err.getvalue())

    def test_error_notice_failure_retries_update(self):
        write_session(SID_A)
        with contextlib.redirect_stderr(io.StringIO()):
            with mock.patch.object(listen, "put_inbox", side_effect=OSError):
                self.tg.fail_send_at, self.tg.send_error = 0, 500
                self.say("важное")                           # ни доставить, ни сказать
                self.assertEqual(len(self.tg.updates), 1)
            self.step()                                      # место появилось — дошло
        self.assertEqual(self.texts(A), ["важное"])
        self.assertEqual((self.tg.updates, len(self.tg.sent), self.p.errors), ([], 1, {}))

    def test_ask_tap_survives_failed_delivery_and_notice(self):
        write_session(SID_A, "Первая")
        write_session(SID_B, "Вторая")
        self.say("важное")
        self.tap("Первая")
        with contextlib.redirect_stderr(io.StringIO()):
            with mock.patch.object(listen, "put_inbox", side_effect=OSError):
                self.tg.fail_send_at, self.tg.send_error = len(self.tg.sent), 500
                self.step()
            self.assertEqual((self.inbox(A), len(self.p.pending())), ([], 1))
            self.step()
        self.assertEqual((self.texts(A), self.p.pending()), (["важное"], {}))
        self.assertNotIn("устарело", [p.get("text") for p in
                                      self.tg.payloads("answerCallbackQuery")])

    def test_full_disk_does_not_crash_or_repeat_notice(self):
        write_session(SID_A)
        self.tg.fail_confirm = True                          # Telegram отдаёт апдейт снова
        err = io.StringIO()
        with contextlib.redirect_stderr(err), \
                mock.patch.object(common, "write_json", side_effect=OSError(28, "полон")):
            self.say("раз")
            self.p.offset = None
            self.step()
        self.assertEqual(len(self.tg.sent), 1)
        self.assertIn("routed.json: OSError", err.getvalue())
        self.say("два")                                      # место появилось
        self.assertIsNone(self.p.unsaved)
        self.assertEqual(self.texts(A), ["два"])

    def test_error_retries_are_capped(self):
        write_session(SID_A)
        real = common.call

        def call(token, method, payload, timeout):
            if method == "sendMessage":
                raise urllib.error.URLError("x")
            return real(token, method, payload, timeout)
        self.tg.add_message("плохое")
        with contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(listen, "ERROR_TRIES", 3), \
                mock.patch.object(listen, "put_inbox", side_effect=OSError) as put, \
                mock.patch.object(common, "call", call):
            for _ in range(5):
                self.step()
        self.assertEqual((put.call_count, self.tg.updates), (3, []))

    # --- сообщение не дождалось занятой сессии ---
    def test_expired_queue_dropped_with_one_notice(self):
        now = int(time.time())
        write_session(SID_A, "Первая", "working")
        for uid, expires in ((1, now - 5), (2, now - 1), (3, now + 60)):
            listen.put_inbox(A, {"update_id": uid, "date": now - 30000, "text": str(uid),
                                 "expires": expires})
        with mock.patch.object(common, "call", side_effect=urllib.error.URLError("x")):
            listen.upkeep(TOKEN, str(CHAT), {})
        self.assertEqual(len(self.inbox(A)), 3)              # связи нет — потом
        for _ in range(2):
            listen.upkeep(TOKEN, str(CHAT), {})
        self.assertEqual([m["text"] for m in self.tg.sent], [
            "⚠️ Не доставлено: сессия «Первая» была занята слишком долго, сообщение устарело."])
        self.assertEqual(self.texts(A), ["3"])

    # --- адрес в начале ---
    def test_prefix_by_key_and_project(self):
        write_session(SID_A, project="My Site")
        write_session(SID_B, project="shop")
        self.say(f"{A}: раз")
        self.say("/my_site два")
        self.say("SHOP: три")
        self.assertEqual((self.texts(A), self.texts(B)), (["раз", "два"], ["три"]))

    def test_prefix_ambiguous_project_asks(self):
        write_session(SID_A, project="shop")
        write_session(SID_B, project="shop")
        self.assertEqual(self.say("shop: кто?"), ["Кому?\n\nshop: кто?"])

    def test_prefix_prefers_live_session_and_exact_listener(self):
        write_session(SID_A, project="shop", beat=100)
        write_session(SID_B, project="shop")
        self.fake_listener("alpha")
        self.say("shop: живой")
        self.assertEqual(self.texts(B), ["живой"])
        self.fake_listener("shop")                           # слушатель с тем же именем — как раньше
        self.say("shop: слушателю")
        self.assertEqual(self.texts("shop"), ["слушателю"])
        self.say("alp: начало имени")
        self.assertEqual(self.texts("alpha"), ["начало имени"])

    # --- «Кому?» и /sessions ---
    def test_ask_tap_delivers_and_selects(self):
        write_session(SID_A, "Первая", "working")
        write_session(SID_B, "Вторая")
        self.say("без адреса")
        self.tap("Первая")
        self.step()
        self.assertEqual(self.texts(A), ["без адреса"])
        self.assertIn("expires", self.inbox(A)[0])
        self.assertEqual(self.current(), A)
        self.assertTrue(self.edits()[-1].startswith("➡️ Первая\n\nбез адреса"))
        self.assertEqual(self.tg.sent[-1]["text"],
                         "⏳ «Первая» занята — передам, когда освободится.")

    def test_ask_tap_on_session_closed_meanwhile(self):
        f = write_session(SID_A, "Первая")
        write_session(SID_B, "Вторая")
        self.say("без адреса")
        f.unlink()
        self.tap("Первая")
        self.step()
        self.assertEqual(self.inbox(A), [])
        self.assertIsNone(self.current())
        self.assertTrue(self.edits()[-1].startswith(
            "⚠️ Не доставлено: сессия «Первая» недоступна."))

    def test_sessions_menu_icons_current_and_tap(self):
        write_session(SID_A, "Б работа", "working")
        write_session(SID_B, "В вопрос", "waiting")
        write_session("cccccccc-1", "А свободна")
        write_session("dddddddd-1", "Мёртвая", beat=100)
        self.fake_listener("alpha")
        self.p.set_current(B)
        for cmd in ("/sessions", "/chats", "/s"):
            self.say(cmd)
            self.assertEqual([b["text"] for b in self.last_buttons()],
                             ["🟢 proj · А свободна", "⏳ proj · Б работа",
                              "✅ 💬 proj · В вопрос", "alpha"])
        for label, text in (("Б работа", "✅ Выбрана сессия: Б работа (работает)"),
                            ("alpha", "✅ Выбрана сессия: alpha")):
            self.say("/sessions")
            self.tap(label)
            self.step()
            self.assertEqual(self.edits()[-1], text)
        self.assertEqual(self.current(), "alpha")

    def test_menu_tap_on_dead_session_does_not_select(self):
        write_session(SID_A, "Первая")
        self.say("/sessions")
        write_session(SID_A, "Первая", beat=100)
        self.tap("Первая")
        self.step()
        self.assertEqual(self.edits()[-1], "⚠️ Сессия «Первая» недоступна — /sessions.")
        self.assertIsNone(self.current())

    def test_labels_show_project_once(self):
        write_session(SID_A, "garden", project="garden")
        write_session(SID_B, None, project="web")
        write_session("cccccccc-1", "Без папки", project=None, cwd=None)
        write_session("dddddddd-1", "Из папки", project=None, cwd="/x/dir/")
        write_session("eeeeeeee-1", "ы" * 60)
        self.say("/sessions")
        labels = [b["text"] for b in self.last_buttons()]
        self.assertEqual(labels[:4], ["🟢 garden", f"🟢 web · {B}", "🟢 Без папки",
                                      "🟢 dir · Из папки"])
        self.assertEqual((len(labels[4]), labels[4][:10]), (listen.BUTTON_LIMIT, "🟢 proj · ы"))
        self.assertIn("🟢 dir · Из папки — свободна", self.tg.sent[-1]["text"])

    def test_session_command_states(self):
        self.p.set_current(A)
        for state, beat, text in (("working", 0, "работает"), ("waiting", 0, "ждёт вашего ответа"),
                                  ("idle", 0, "свободна"), ("idle", 100, "недоступна")):
            write_session(SID_A, "Первая", state, beat)
            for cmd in ("/session", "/chat"):
                self.assertEqual(self.say(cmd), [f"Текущая сессия: Первая\nСостояние: {text}"])

    def test_session_command_without_current(self):
        write_session(SID_A, "Первая")
        self.assertEqual(self.say("/session"), ["Открыта одна сессия: Первая — сообщения без "
                                                "адреса идут ей.\nСостояние: свободна"])
        self.fake_listener("alpha")
        self.assertEqual(self.say("/session"), ["Текущая сессия не выбрана — /sessions."])

    def test_status(self):
        now = time.time()
        write_session(SID_A, "А", "working", state_since=now - 10)
        write_session(SID_B, "Б", "waiting", state_since=now - 5 * 60 - 1)
        write_session("cccccccc-1", "В", state_since=now - 125 * 60)
        self.p.set_current(B)
        head = ("Открытые сессии:\n⏳ proj · А — работает, меньше минуты\n"
                "✅ 💬 proj · Б — ждёт вашего ответа, 5 мин\n🟢 proj · В — свободна, 2 ч 5 мин")
        tail = "\n\nУведомления: включены\nРежим: выкл"
        self.assertEqual(self.say("/status"), [head + tail])
        self.fake_listener("alpha")
        self.assertEqual(self.say("/status"), [
            head + "\n\nСессии, которые слушают Telegram:\n· alpha" + tail])

    # --- сессия закрылась, не забрав сообщение ---
    def drop(self, gone, after=0.0):
        before = len(self.tg.sent)
        with mock.patch.object(listen, "CLOSED_AFTER", after):
            listen.drop_closed(TOKEN, str(CHAT), gone)
        return [m["text"] for m in self.tg.sent[before:]]

    def test_closed_session_messages_dropped_with_one_notice(self):
        f = write_session(SID_A, "Первая")
        self.say("раз")
        self.say("два")
        gone = {}
        self.assertEqual((self.drop(gone), gone), ([], {}))  # жива
        f.unlink()
        self.assertEqual(self.drop(gone, 120), [])           # ещё может вернуться
        self.assertEqual(self.texts(A), ["раз", "два"])
        self.assertEqual(self.drop(gone), [
            "⚠️ Не доставлено: сессия «Первая» закрылась, сообщение не передано."])
        self.assertEqual((self.inbox(A), gone, self.drop(gone)), ([], {}, []))

    def test_session_back_during_notice_keeps_files(self):
        listen.put_inbox(A, {"update_id": 1, "date": int(time.time()), "text": "x"})
        self.tg.on_send = lambda p: write_session(SID_A)
        self.assertEqual(len(self.drop({})), 1)
        self.assertEqual(self.texts(A), ["x"])

    def test_stale_session_dropped_returned_session_kept(self):
        write_session(SID_A, "Первая")
        self.say("раз")
        gone = {}
        write_session(SID_A, "Новое имя", beat=100)
        self.drop(gone, 120)
        gone[A] -= 100
        write_session(SID_A, "Новое имя")                    # вернулась — отсчёт заново
        self.drop(gone, 120)
        self.assertEqual(gone, {})
        write_session(SID_A, "Новое имя", beat=100)
        self.assertEqual(self.drop(gone, 120), [])
        gone[A] -= 121
        self.assertIn("«Новое имя»", self.drop(gone, 120)[0])
        self.assertEqual(self.inbox(A), [])

    def test_drop_retried_without_network_and_listeners_untouched(self):
        now = int(time.time())
        listen.put_inbox(A, {"update_id": 1, "date": now, "text": "x"})
        listen.put_inbox("alpha", {"update_id": 2, "date": now, "text": "y"})
        with mock.patch.object(common, "call", side_effect=urllib.error.URLError("x")) as call:
            self.drop({})
        self.assertEqual(call.call_count, 1)
        self.assertEqual(self.texts(A), ["x"])
        self.assertIn(f"«{A}»", self.drop({})[0])            # названия нет — key
        self.assertEqual((self.texts(A), self.texts("alpha")), ([], ["y"]))

    # --- tidy ---
    def test_tidy_counts_taken_age_from_the_claim(self):
        listen.put_inbox(A, {"update_id": 1, "date": int(time.time()), "text": "x"})
        f = common.inbox_dir(A) / "1.json"
        os.utime(f, (time.time() - 600,) * 2)                # долго ждало в ящике
        taken = f.with_name("1.json.1.ab.taken")
        time.sleep(0.05)
        os.rename(f, taken)
        listen.tidy()
        self.assertTrue(taken.exists())
        with mock.patch.object(listen, "LEFTOVER_AGE", -1):
            listen.tidy()
        self.assertFalse(taken.exists())

    def test_tidy_respects_expires(self):
        now = int(time.time())
        listen.put_inbox(A, {"update_id": 1, "date": now - 3600, "text": "ждёт",
                             "expires": now + 60})
        listen.put_inbox(A, {"update_id": 2, "date": now - 60, "text": "истекло",
                             "expires": now - 1})
        self.assertEqual(listen.tidy(), {"expired"})
        self.assertEqual(self.texts(A), ["ждёт"])
        listen.put_inbox("p", {"update_id": 3, "date": now - 1000, "text": "старое"})
        self.assertEqual(listen.tidy(), {"old"})


class Outbox(TelegramTestCase):
    LONG_REPLY = ("Проверено подключение базы данных. " * 155).strip()

    def put(self, name="s-aaaaaaaa-1-x", age=0, **extra):
        f = common.outbox_dir() / f"{name}.json"
        common.write_json(f, dict({"v": 1, "key": A, "session_id": SID_A, "title": "Отчёт",
                                   "text": "готово", "reply_to": None, "silent": False}, **extra))
        os.utime(f, (time.time() - age,) * 2)
        return f

    def run_send(self, f):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = send.main(["--outbox", str(f)])
        self.outputs.append(err.getvalue())
        return code

    def left(self):
        return sorted(f.name for f in common.outbox_dir().iterdir())

    def test_plain(self):
        self.assertEqual(self.run_send(self.put()), 0)
        self.assertEqual(self.tg.sent, [{"chat_id": str(CHAT), "text": "✅ Отчёт · Готово\n\nготово"}])
        self.assertEqual(common.sent_project(500), A)
        self.assertEqual(self.left(), [])

    def test_no_title(self):
        self.run_send(self.put(title=None))
        self.run_send(self.put(title=" "))
        self.assertEqual([p["text"] for p in self.tg.sent], ["✅ Чат Claude · Готово\n\nготово"] * 2)

    def test_reply_silent_split(self):
        self.assertEqual(self.run_send(self.put(text=self.LONG_REPLY, reply_to=77, silent=True)), 0)
        first, second = self.tg.sent
        self.assertEqual(first["reply_parameters"],
                         {"message_id": 77, "allow_sending_without_reply": True})
        self.assertNotIn("reply_parameters", second)
        self.assertTrue(first["disable_notification"] and second["disable_notification"])
        self.assertTrue(all(common.utf16_len(p["text"]) <= 4096 for p in self.tg.sent))
        self.assertEqual("".join(p["text"] for p in self.tg.sent), "✅ Отчёт · Готово\n\n" + self.LONG_REPLY)
        self.assertEqual((common.sent_project(500), common.sent_project(501)), (A, A))

    def test_permanent_failure_kept_as_failed(self):
        self.tg.fail_send_at = 0                             # HTTP 400
        f = self.put()
        self.assertNotEqual(self.run_send(f), 0)
        self.assertEqual(self.left(), [f.name + ".failed"])
        listen.sweep_outbox(TOKEN, str(CHAT))
        self.assertEqual([p["text"] for p in self.tg.sent[1:]],
                         ["⚠️ Ответ сессии «Отчёт» не удалось отправить."])      # один раз

    def test_permanent_failure_when_notice_fails_too(self):
        f = self.put()
        with mock.patch.object(common, "call", side_effect=urllib.error.HTTPError(
                "https://telegram.invalid", 403, "err", {}, None)) as call:
            self.assertEqual(self.run_send(f), send.FAILED)
        self.assertEqual(call.call_count, 2)
        self.assertEqual(self.left(), [f.name + ".failed"])

    def test_lone_surrogates_stripped(self):
        f = self.put()
        f.write_text(json.dumps({"key": A, "title": "Чат \ud83d", "session_id": "\ud83d",
                                 "text": self.LONG_REPLY + "\ud83d конец 😀"}))
        self.assertEqual(self.run_send(f), 0)
        self.assertEqual("".join(p["text"] for p in self.tg.sent),
                         "✅ Чат · Готово\n\n" + self.LONG_REPLY + " конец 😀")
        self.assertEqual(self.left(), [])
        self.assertEqual(common.sent_project(501), A)

    def test_bad_key_not_recorded(self):
        for key in (["x"], 5, "../x", None):
            self.assertEqual(self.run_send(self.put(key=key)), 0)
        self.assertEqual(common.read_json(common.sent_map_path(), {}), {})
        common.write_json(common.sent_map_path(),
                          {"900": {"project": ["x"], "at": time.time()}})
        self.assertIsNone(common.sent_project(900))

    def test_sweep_capped(self):
        for i in range(7):
            self.put(f"s-{i}", age=40)
        listen.sweep_outbox(TOKEN, str(CHAT))
        self.assertEqual((len(self.tg.sent), len(self.left())), (5, 2))
        listen.sweep_outbox(TOKEN, str(CHAT))
        self.assertEqual((len(self.tg.sent), self.left()), (7, []))

    def test_tidy_cleans_day_old_leftovers(self):
        day = 25 * 3600
        for folder in (common.outbox_dir(), common.sessions_dir()):
            for name, age in (("a.json.failed", day), (".b.tmp", day), ("c.failed", 60),
                              (".d.tmp", 3600)):
                common.write_json(folder / name, {})
                os.utime(folder / name, (time.time() - age,) * 2)
        waiting = self.put(age=day)                          # ещё не отправлен — не мусор
        write_session(SID_A, beat=day)
        self.assertEqual(listen.tidy(), set())
        self.assertEqual(self.left(), [".d.tmp", "c.failed", waiting.name])
        self.assertEqual(sorted(f.name for f in common.sessions_dir().iterdir()),
                         [".d.tmp", "c.failed"])

    def test_bad_file_failed_missing_file_nonzero(self):
        f = self.put(text=None)
        self.assertNotEqual(self.run_send(f), 0)
        self.assertEqual(self.left(), [f.name + ".failed"])
        self.assertNotEqual(self.run_send(f), 0)
        self.assertEqual([p["text"] for p in self.tg.sent],
                         ["⚠️ Ответ сессии «Отчёт» не удалось отправить."])

    def test_no_config_leaves_file(self):
        self.config.unlink()
        f = self.put()
        self.assertEqual(self.run_send(f), 2)
        self.assertEqual(self.left(), [f.name])

    def test_temporary_failure_resumes_from_unsent_part(self):
        self.tg.fail_send_at, self.tg.send_error = 1, 500
        f = self.put(text=self.LONG_REPLY)
        self.assertNotEqual(self.run_send(f), 0)
        self.assertEqual(self.left(), [f.name])
        os.utime(f, (time.time() - 40,) * 2)
        listen.sweep_outbox(TOKEN, str(CHAT))
        self.assertEqual(self.left(), [])
        texts = [p["text"] for p in self.tg.sent]
        self.assertEqual(len(texts), 3)                      # 1-я часть — один раз
        self.assertEqual(texts[1], texts[2])

    def test_partially_delivered_old_outbox_preserves_original_chunk_boundaries(self):
        f = self.put(text=self.LONG_REPLY, sent=1)
        old_parts = common.split_text(f"✅ Отчёт\n\n{self.LONG_REPLY}")
        self.assertEqual(self.run_send(f), 0)
        self.assertEqual([part["text"] for part in self.tg.sent], old_parts[1:])

    def test_abandoned_sending_resumed_after_5_minutes(self):
        f = self.put(text=self.LONG_REPLY)
        with mock.patch.object(common, "record_sent", side_effect=SystemExit):   # упал
            with self.assertRaises(SystemExit):
                send.send_outbox(f, TOKEN, str(CHAT))
        left = common.outbox_dir() / self.left()[0]
        self.assertEqual(left.suffix, ".sending")
        common.write_json(left, dict(common.read_json(left, {}), sent=1))
        listen.sweep_outbox(TOKEN, str(CHAT))                # ещё свежий
        self.assertEqual(len(self.tg.sent), 1)
        os.utime(left, (time.time() - 301,) * 2)
        listen.sweep_outbox(TOKEN, str(CHAT))
        self.assertEqual(self.left(), [])
        self.assertEqual("".join(p["text"] for p in self.tg.sent), "✅ Отчёт · Готово\n\n" + self.LONG_REPLY)
        with contextlib.redirect_stderr(io.StringIO()):      # второй опоздал с тем же именем
            self.assertEqual(send.send_outbox(left, TOKEN, str(CHAT)), send.FAILED)

    def test_progress_saved_and_claim_refreshes_age(self):
        self.put(text=self.LONG_REPLY, age=1000)
        seen = []

        def look(p):
            f = common.outbox_dir() / self.left()[0]
            seen.append((common.read_json(f, {}).get("sent"), time.time() - f.stat().st_mtime < 60))
        self.tg.on_send = look
        listen.sweep_outbox(TOKEN, str(CHAT))
        self.assertEqual(seen, [(0, True), (1, True)])

    def test_sweep_only_old_files(self):
        fresh = self.put("s-1", age=5)
        self.put("s-2", age=40)
        listen.sweep_outbox(TOKEN, str(CHAT))
        self.assertEqual(self.left(), [fresh.name])
        listen.sweep_outbox(TOKEN, str(CHAT))
        self.assertEqual(len(self.tg.sent), 1)

    def test_sweep_stops_on_network_error(self):
        self.put("s-1", age=40)
        self.put("s-2", age=40)
        err = io.StringIO()
        with mock.patch.object(common, "call", side_effect=urllib.error.URLError("x")) as call, \
                contextlib.redirect_stderr(err):
            listen.sweep_outbox(TOKEN, str(CHAT))
        self.assertEqual(call.call_count, 1)
        self.assertEqual(self.left(), ["s-1.json", "s-2.json"])

    def test_no_double_send_when_mod_and_daemon_race(self):
        f = self.put(age=40)
        inside, go = threading.Event(), threading.Event()

        def slow(p):
            inside.set()
            go.wait(5)
        self.tg.on_send = slow
        t = threading.Thread(target=send.send_outbox, args=(f, TOKEN, str(CHAT)))
        t.start()
        inside.wait(5)
        listen.sweep_outbox(TOKEN, str(CHAT))                # мод ещё отправляет
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertNotEqual(send.send_outbox(f, TOKEN, str(CHAT)), 0)
        go.set()
        t.join(5)
        self.assertEqual(len(self.tg.sent), 1)
        self.assertEqual(self.left(), [])

    def test_daemon_drops_closed(self):
        listen.put_inbox(A, {"update_id": 1, "date": int(time.time()), "text": "x"})
        self.tg.on_send = lambda p: setattr(self.tg, "get_error_always", 401)
        common.write_json(listen.path("menu.json"), listen.BOT_COMMANDS)
        with mock.patch.object(listen, "CLOSED_AFTER", 0), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(listen.main(["--daemon"], out=io.StringIO()), 0)
        self.assertIn("закрылась", self.tg.sent[0]["text"])

    def test_daemon_sweeps(self):
        self.put(age=40)
        self.tg.on_send = lambda p: setattr(self.tg, "get_error_always", 401)   # и остановить
        common.write_json(listen.path("menu.json"), listen.BOT_COMMANDS)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(listen.main(["--daemon"], out=io.StringIO()), 0)
        self.assertEqual([p["text"] for p in self.tg.sent], ["✅ Отчёт · Готово\n\nготово"])


class Notify(TelegramTestCase):
    """ccask.py за компьютером: уведомления включены и выключены."""

    def run_event(self, kind, **extra):
        before = len(self.tg.sent)
        self.event_number = getattr(self, "event_number", 0) + 1
        event = dict({"hook_event_name": kind, "session_id": SID_A, "cwd": "/x/p",
                      "message": "м", "last_assistant_message": "готово",
                      "notification_type": "elicitation_dialog",
                      "prompt_id": f"fixture-{self.event_number}"}, **extra)
        self.assertEqual(run_ccask(event), ("", 0))
        return [m["text"] for m in self.tg.sent[before:]]

    def both(self):
        return self.run_event("Stop") + self.run_event("Notification")

    def test_unregistered_session_keeps_old_rule(self):
        self.assertEqual(self.both(), [])                    # регистрации нет
        write_session(SID_A, beat=100)                       # мод больше не отмечается
        self.assertEqual(self.both(), [])
        self.assertEqual(self.tg.calls, [])
        (self.home / ".claude" / "hooks" / ".ccask-away").write_text(str(time.time() + 600))
        self.assertEqual(len(self.both()), 2)

    def test_on_by_default_and_when_unreadable(self):
        write_session(SID_A, None)
        self.assertTrue(common.notify_on())
        self.assertEqual(self.both(), ["✅ proj · Готово\n\nготово", "❓ proj · Нужен ответ\n\nм"])
        for broken in ("не json", "[]", "{}"):
            common.notify_path().write_text(broken)
            self.assertTrue(common.notify_on(), broken)
            self.assertEqual(len(self.both()), 2, broken)

    def test_off_is_silent_at_computer_but_not_away(self):
        write_session(SID_A)
        common.write_json(common.notify_path(), {"on": False})
        self.assertFalse(common.notify_on())
        self.assertEqual(self.both(), [])
        (self.home / ".claude" / "hooks" / ".ccask-away").write_text(str(time.time() + 600))
        self.assertEqual(len(self.both()), 2)

    def test_exclusions_stay(self):
        write_session(SID_A)
        self.assertEqual(self.run_event("Notification", notification_type="idle_prompt"), [])
        write_session(SID_A, tg_turn=True)
        self.assertEqual(self.run_event("Stop"), [])
        write_session(SID_A, tg_turn_until=time.time() + 30)
        self.assertEqual(self.run_event("Stop"), [])

    def ask_registered(self):
        write_session(SID_A)
        self.assertTrue(common.notify_on())
        self.tg.on_send = lambda p: self.tg.add_callback(nonce_of(p) + ":0") \
            if "reply_markup" in p else None
        return run_ccask(dict(ask_event([QUESTION]), session_id=SID_A))

    def test_question_stays_in_terminal_at_computer(self):
        self.assertEqual(self.ask_registered(), ("", 0))
        self.assertEqual(self.tg.calls, [])

    def test_question_of_same_session_goes_to_telegram_when_away(self):
        (self.home / ".claude" / "hooks" / ".ccask-away").write_text(str(time.time() + 600))
        out, code = self.ask_registered()
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["updatedInput"]["answers"],
                         {"Какой вариант?": "Первый"})

    def test_header_project_from_registration(self):
        write_session(SID_A, "Отчёт", project="web")
        self.assertEqual(self.run_event("Stop"), ["✅ web · Отчёт · Готово\n\nготово"])
        write_session(SID_A, "Отчёт", project=None)
        self.assertEqual(self.run_event("Stop"), ["✅ p · Отчёт · Готово\n\nготово"])

    def test_fork_failure_sends_in_the_hook_itself(self):
        write_session(SID_A)
        with mock.patch.object(os, "fork", side_effect=OSError):
            self.assertEqual(self.run_event("Stop"), ["✅ proj · Чат · Готово\n\nготово"])
        self.assertEqual(common.sent_entry(500)["project"], A)

    def test_header_with_title(self):
        write_session(SID_A, "Мой отчёт")
        self.assertEqual(self.both(), ["✅ proj · Мой отчёт · Готово\n\nготово",
                                       "❓ proj · Мой отчёт · Нужен ответ\n\nм"])
        write_session(SID_A, "Короткое имя\nСодержимое запроса")
        self.assertEqual(self.run_event("Stop"), ["✅ proj · Готово\n\nготово"])
        write_session(SID_A, None)
        self.assertEqual(self.run_event("Stop"), ["✅ proj · Готово\n\nготово"])

    def test_header_does_not_repeat_project(self):
        for title, header in (("", "proj"), ("proj", "proj"),
                              ("proj · s-aaaaaaaa", "proj · s-aaaaaaaa")):
            write_session(SID_A, title)
            self.assertEqual(self.run_event("Stop"), [f"✅ {header} · Готово\n\nготово"], title)

    def test_native_prompt_identity_deduplicates_without_eating_equal_later_results(self):
        write_session(SID_A)
        sent = ["✅ proj · Чат · Готово\n\nготово"]
        self.assertEqual(self.run_event("Stop", prompt_id="fixture-prompt"), sent)
        self.assertEqual(self.run_event("Stop", prompt_id="fixture-prompt"), [])
        self.assertEqual(self.run_event("Stop", prompt_id="two"), sent)
        self.assertEqual(self.run_event("Stop", prompt_id="fixture-prompt"), [])
        db = self.config.with_name("hook-events.sqlite3")
        self.assertEqual(db.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(b"fixture-prompt", db.read_bytes())

    def test_digest_fallback_expires_only_when_prompt_identity_is_unavailable(self):
        (self.home / ".claude" / "hooks" / ".ccask-away").write_text(str(time.time() + 600))
        t = time.time()
        with mock.patch.object(time, "time", return_value=t):
            self.assertEqual(len(self.run_event("Stop", prompt_id=None)), 1)
            self.assertEqual(self.run_event("Stop", prompt_id=None), [])
        with mock.patch.object(time, "time", return_value=t + 61):
            self.assertEqual(len(self.run_event("Stop", prompt_id=None)), 1)

    def test_secondary_sources_are_silent_even_with_direct_text_and_questions(self):
        write_session(SID_A, tg_turn=True)
        self.tg.on_send = lambda p: self.tg.add_callback(nonce_of(p) + ":0") if "reply_markup" in p else None
        for field in (
            {"isSidechain": True}, {"agent_id": "child"}, {"agentId": "child"},
            {"parent_session_id": "parent"}, {"parentAgentId": "parent"},
            {"agent_transcript_path": "/tmp/child.jsonl"},
            {"transcript_path": "/tmp/session/subagents/agent-child.jsonl"},
            {"stop_hook_active": True},
        ):
            with self.subTest(field=field):
                self.assertEqual(self.run_event("Stop", **field), [])
                self.assertEqual(self.run_event("Notification", **field), [])
                question = dict(ask_event([QUESTION]), session_id=SID_A, **field)
                self.assertEqual(run_ccask(question), ("", 0))
        self.assertEqual(self.tg.calls, [])
        write_session(SID_A)
        self.assertEqual(len(self.run_event("Stop", agent_type="Main agent")), 1)

    def test_notification_allowlist_and_repeated_actual_question(self):
        write_session(SID_A)
        for kind in (None, "idle_prompt", "permission_prompt", "task_notification", "auth_success"):
            self.assertEqual(self.run_event("Notification", notification_type=kind), [])
        first = self.run_event("Notification", prompt_id="same", message="Продолжить работу?")
        self.assertEqual(first, ["❓ proj · Чат · Нужен ответ\n\nПродолжить работу?"])
        self.assertEqual(self.run_event("Notification", prompt_id="same", message="Продолжить работу?"), [])
        self.assertEqual(len(self.run_event("Notification", prompt_id="same", message="Выбрать файл?")), 1)

    def test_transcript_discards_synthetic_parent_turns_and_secondary_final_echoes(self):
        write_session(SID_A)
        self.assertEqual(
            self.run_event("Stop", last_assistant_message="<task-notification>internals</task-notification>"),
            [],
        )
        transcript = self.home / "conversation.jsonl"

        def record(role, text, **extra):
            return {"type": role, "sessionId": SID_A, "uuid": "fixture-" + role,
                    "message": {"content": text}, **extra}

        def write(*records):
            transcript.write_text("".join(json.dumps(row) + "\n" for row in records))

        for special in ("task-notification", "local-command-stdout", "system-reminder", "hook-output"):
            write(record("user", f"<{special}>synthetic</{special}>"),
                  record("assistant", "готово"))
            self.assertEqual(self.run_event("Stop", transcript_path=str(transcript)), [])
        write(record("user", "Реальный вопрос"), record("assistant", "готово", isSidechain=True))
        self.assertEqual(self.run_event("Stop", transcript_path=str(transcript)), [])
        write(record("user", "Реальный вопрос"), record("assistant", "готово", sessionId="another-session"))
        self.assertEqual(self.run_event("Stop", transcript_path=str(transcript)), [])
        write(record("user", "Реальный вопрос"),
              record("assistant", "Проверки прошли."),
              record("assistant", "не отправлять", isSidechain=True))
        self.assertEqual(
            self.run_event("Stop", transcript_path=str(transcript), last_assistant_message=None),
            ["✅ proj · Чат · Готово\n\nПроверки прошли."],
        )

    def test_transcript_anchor_deduplicates_legacy_stop_and_ignores_tool_preamble(self):
        write_session(SID_A)
        transcript = self.home / "conversation.jsonl"
        event = {"transcript_path": str(transcript), "prompt_id": None, "last_assistant_message": None}
        preamble = {"type": "assistant", "message": {
            "content": [{"type": "text", "text": "Вызываю инструмент"}, {"type": "tool_use"}]}}
        transcript.write_text(json.dumps({"type": "user", "uuid": "one", "message": {"content": "owner"}})
                              + "\n" + json.dumps(preamble))
        self.assertEqual(self.run_event("Stop", **event), [])
        for marker in ("one", "two"):
            transcript.write_text(json.dumps({"type": "user", "uuid": marker, "message": {"content": "owner"}})
                                  + "\n" + json.dumps({"type": "assistant", "message": {"content": "готово"}}))
            self.assertEqual(len(self.run_event("Stop", **event)), 1)
            self.assertEqual(self.run_event("Stop", **event), [])

    def test_lagging_transcript_never_claims_a_new_direct_answer_as_an_old_prompt(self):
        write_session(SID_A)
        transcript = self.home / "conversation.jsonl"
        transcript.write_text(
            json.dumps({"type": "user", "uuid": "old-user", "message": {"content": "Прежний вопрос"}})
            + "\n" + json.dumps({"type": "assistant", "message": {"content": "Прежний ответ"}}),
        )
        legacy = {"transcript_path": str(transcript), "prompt_id": None}
        self.assertEqual(len(self.run_event("Stop", **legacy, last_assistant_message="Прежний ответ")), 1)
        self.assertEqual(len(self.run_event("Stop", **legacy, last_assistant_message="Новый ответ")), 1)
        self.assertEqual(self.run_event("Stop", **legacy, last_assistant_message="Новый ответ"), [])
        self.assertEqual(
            len(self.run_event("Stop", **legacy, last_assistant_message="Прежний ответ",
                               message_id="actual-native-message")), 1,
        )

    def test_lagging_synthetic_prompt_does_not_drop_an_unmatched_owner_answer(self):
        write_session(SID_A)
        transcript = self.home / "conversation.jsonl"
        transcript.write_text(
            json.dumps({"type": "user", "prompt_id": "synthetic", "message": {
                "content": "<task-notification>Фоновая работа завершилась</task-notification>",
            }}) + "\n" + json.dumps({"type": "assistant", "message": {"content": "Фоновый ответ"}}),
        )
        event = {"transcript_path": str(transcript)}
        self.assertEqual(self.run_event("Stop", **event, prompt_id=None,
                                        last_assistant_message="Фоновый ответ"), [])
        self.assertEqual(self.run_event("Stop", **event, prompt_id="synthetic",
                                        last_assistant_message="Нет совпадения"), [])
        self.assertEqual(
            self.run_event("Stop", **event, prompt_id=None, last_assistant_message="Новый ответ владельцу"),
            ["✅ proj · Чат · Готово\n\nНовый ответ владельцу"],
        )

    def test_rejected_mirror_can_be_attempted_again_but_ambiguous_result_cannot(self):
        write_session(SID_A)
        # The actual detached subprocess path is exercised separately.
        with mock.patch.object(os, "fork", side_effect=OSError):
            self.tg.fail_send_at, self.tg.send_error = 0, 400
            self.assertEqual(len(self.run_event("Stop", prompt_id="confirmed-rejection")), 1)
            self.assertEqual(len(self.run_event("Stop", prompt_id="confirmed-rejection")), 1)
            self.assertEqual(self.run_event("Stop", prompt_id="confirmed-rejection"), [])
            self.tg.fail_send_at, self.tg.send_error = 2, 500
            self.assertEqual(len(self.run_event("Stop", prompt_id="ambiguous")), 1)
            self.assertEqual(self.run_event("Stop", prompt_id="ambiguous"), [])
        self.assertEqual(len(self.tg.sent), 3)

    def test_rejected_question_can_retry_but_delivered_timeout_does_not_repeat(self):
        write_session(SID_A, tg_turn=True)
        config = common.read_json(self.config, {})
        common.write_json(self.config, dict(config, wait_timeout_sec=0.02))
        event = dict(ask_event([QUESTION]), session_id=SID_A, prompt_id="ask", tool_use_id="first-tool")
        self.tg.fail_send_at, self.tg.send_error = 0, 400
        self.assertEqual(run_ccask(event), ("", 0))
        self.assertEqual(run_ccask(event), ("", 0))
        self.assertEqual(len(self.tg.sent), 2)
        edit = self.tg.payloads("editMessageText")[-1]
        self.assertTrue(edit["text"].startswith("⌛️ proj · Чат · Время вышло. Вопрос передан в терминал"))
        self.assertNotIn("Нужен ответ", edit["text"])
        self.assertEqual(edit["reply_markup"], {"inline_keyboard": []})
        self.assertEqual(run_ccask(event), ("", 0))
        self.assertEqual(len(self.tg.sent), 2)

    def test_duplicate_tool_use_and_secret_questions_do_not_send_again(self):
        write_session(SID_A, tg_turn=True)
        self.tg.on_send = lambda p: self.tg.add_callback(nonce_of(p) + ":0") if "reply_markup" in p else None
        event = dict(ask_event([QUESTION]), session_id=SID_A, prompt_id="one", tool_use_id="question-1")
        self.assertIn("Первый", run_ccask(event)[0])
        edit = self.tg.payloads("editMessageText")[-1]["text"]
        self.assertTrue(edit.startswith("✅ proj · Чат · Ответ принят"))
        self.assertNotIn("Нужен ответ", edit)
        before = len(self.tg.calls)
        self.assertEqual(run_ccask(event), ("", 0))
        secret = dict(ask_event([QUESTION | {"isSecret": True}]), session_id=SID_A, tool_use_id="question-2")
        self.assertEqual(run_ccask(secret), ("", 0))
        self.assertEqual(len(self.tg.calls), before)


class DetachedMirror(TelegramTestCase):
    """Exercise the detached process with a file-backed fake Telegram response."""

    def setUp(self):
        super().setUp()
        write_session(SID_A)
        self.wrapper = self.home / "hook.py"
        self.response = self.home / "reply.json"
        self.wrapper.write_text(
            "import io, os, runpy, sys, time, urllib.request\n"
            "from pathlib import Path\n"
            f"sys.path.insert(0, {str(PROJECT)!r})\n"
            f"home = Path({str(self.home)!r})\n"
            "def fake(req, timeout=None):\n"
            "    pending = home / f'.request-{os.getpid()}'\n"
            "    pending.write_bytes(req.data)\n"
            "    pending.rename(home / f'request-{os.getpid()}.json')\n"
            "    response = home / 'reply.json'\n"
            "    deadline = time.monotonic() + 90\n"
            "    while not response.exists() and home.exists() and time.monotonic() < deadline:\n"
            "        time.sleep(0.02)\n"
            "    return io.BytesIO(response.read_bytes())\n"
            "urllib.request.urlopen = fake\n"
            f"runpy.run_path({str(PROJECT / 'ccask.py')!r}, run_name='__main__')\n")

    def hook(self):
        event = {"hook_event_name": "Stop", "session_id": SID_A, "cwd": "/x/p",
                 "last_assistant_message": "готово", "prompt_id": "detached-fixture"}
        res = subprocess.run([sys.executable, "-B", str(self.wrapper)], input=json.dumps(event),
                             capture_output=True, text=True, timeout=90)
        self.assertEqual((res.returncode, res.stdout, res.stderr), (0, "", ""))

    def requests(self):
        return list(self.home.glob("request-*.json"))

    def request(self):
        deadline = time.monotonic() + 90
        while not self.requests() and time.monotonic() < deadline:
            time.sleep(0.02)
        files = self.requests()
        self.assertEqual(len(files), 1)
        return json.loads(files[0].read_bytes())

    def respond(self, message_id):
        response = self.response.with_suffix(".tmp")
        response.write_text(json.dumps({"ok": True, "result": {"message_id": message_id}}))
        response.rename(self.response)
        deadline = time.monotonic() + 90
        while not common.sent_entry(message_id) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(common.sent_entry(message_id).get("project"), A)

    def test_silent_transport_does_not_delay_the_hook(self):
        self.hook()
        payload = self.request()
        self.assertEqual(payload["text"], "✅ proj · Чат · Готово\n\nготово")
        self.assertFalse(common.sent_entry(7))
        self.respond(7)

    def test_second_hook_cannot_send_while_first_is_in_flight(self):
        self.hook()
        self.request()
        self.hook()
        self.respond(8)
        self.assertEqual(len(self.requests()), 1)


class TelegramTurn(TelegramTestCase):
    """ccask.py: ход начат из Telegram."""

    config_extra = {"wait_timeout_sec": 2}

    def setUp(self):
        super().setUp()
        self.away = self.home / ".claude" / "hooks" / ".ccask-away"
        self.away.write_text(str(time.time() + 600))

    def mirrored(self, kind="Stop", sid=SID_A):
        before = len(self.tg.sent)
        self.event_number = getattr(self, "event_number", 0) + 1
        event = {"hook_event_name": kind, "session_id": sid, "cwd": "/x/p", "message": "м",
                 "last_assistant_message": "готово", "notification_type": "elicitation_dialog",
                 "prompt_id": f"fixture-{self.event_number}"}
        self.assertEqual(run_ccask(event), ("", 0))
        return len(self.tg.sent) - before

    def ask(self):
        self.tg.on_send = lambda p: self.tg.add_callback(nonce_of(p) + ":0") \
            if "reply_markup" in p else None
        out, code = run_ccask(dict(ask_event([QUESTION]), session_id=SID_A))
        self.assertEqual(code, 0)
        return "Первый" in out

    def test_only_stop_skipped(self):
        for extra in ({"tg_turn": True}, {"tg_turn_until": time.time() + 30}):
            write_session(SID_A, **extra)
            self.assertEqual([self.mirrored(k) for k in ("Stop", "Notification")], [0, 1])

    def test_running_turn_counts_as_away(self):
        self.away.unlink()
        common.write_json(common.notify_path(), {"on": False})
        write_session(SID_A, tg_turn=True)
        self.assertEqual([self.mirrored(k) for k in ("Stop", "Notification")], [0, 1])
        self.assertEqual(self.tg.sent[-1]["text"], "❓ proj · Чат · Нужен ответ\n\nм")
        self.assertTrue(self.ask())

    def test_grace_stale_or_absent_is_not_away(self):
        self.away.unlink()
        common.write_json(common.notify_path(), {"on": False})
        for extra in ({"tg_turn_until": time.time() + 30}, {"tg_turn": True, "beat": 100},
                      {"tg_turn": True, "beat": -100}, {"tg_turn": "да"}, {}):
            write_session(SID_A, **extra)
            self.assertEqual((self.mirrored("Notification"), self.ask()), (0, False), extra)
        (common.sessions_dir() / f"{SID_A}.json").write_text("[1")
        self.assertEqual((self.mirrored("Notification"), self.ask()), (0, False))
        self.assertEqual(self.tg.calls, [])

    def test_other_turns_mirrored(self):
        self.assertEqual(self.mirrored(), 1)                 # регистрации нет
        write_session(SID_A, tg_turn_until=time.time() - 1)
        self.assertEqual(self.mirrored(), 1)
        write_session(SID_A, tg_turn=True, beat=100)         # мод умер — ответ не отправит
        self.assertEqual(self.mirrored(), 1)
        write_session(SID_A, tg_turn_until="завтра")
        self.assertEqual(self.mirrored(), 1)
        write_session(SID_A, tg_turn=True)
        self.assertEqual(self.mirrored(sid=SID_B), 1)        # чужая сессия

    def question_with(self, *messages, answer):
        def script(p):
            if "reply_markup" in p:
                self.tg.on_send = None
                for text, extra in messages:
                    self.tg.add_message(text, **extra)
                self.tg.add_message(answer, reply_to=self.tg.last_sent_message_id)
        self.tg.on_send = script
        out, _ = run_ccask(ask_event([QUESTION]))
        spooled = [common.read_json(f, {})["message"]["text"]
                   for f in common.spool_dir().glob("*.json")] if common.spool_dir().exists() else []
        return json.loads(out)["hookSpecificOutput"]["updatedInput"]["answers"], spooled

    def test_reply_to_other_message_is_not_an_answer(self):
        foreign_reply = ("другой сессии", {"reply_to": 77})
        self.assertEqual(self.question_with(foreign_reply, answer="мой ответ"),
                         ({"Какой вариант?": "мой ответ"}, []))
        previous_question = self.tg.last_sent_message_id
        common.write_json(common.listeners_dir() / f"{os.getpid()}-daemon.json",
                          {"pid": os.getpid(), "start": common.proc_start(os.getpid())})
        self.tg.updates.clear()
        self.assertEqual(self.question_with(("старый вопрос", {"reply_to": previous_question}), answer="да"),
                         ({"Какой вариант?": "да"}, ["старый вопрос"]))

    def test_plain_text_is_spooled_while_waiting_for_reply(self):
        common.write_json(common.listeners_dir() / f"{os.getpid()}-daemon.json",
                          {"pid": os.getpid(), "start": common.proc_start(os.getpid())})
        self.assertEqual(self.question_with(("другой разговор", {}), answer="свой"),
                         ({"Какой вариант?": "свой"}, ["другой разговор"]))

    def test_idle_prompt_still_ignored(self):
        write_session(SID_A, tg_turn=True)
        run_ccask({"hook_event_name": "Notification", "notification_type": "idle_prompt",
                   "session_id": SID_A, "message": "м"})
        self.assertEqual(self.tg.calls, [])


if __name__ == "__main__":
    unittest.main()
