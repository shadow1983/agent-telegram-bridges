"""Характеризационные тесты ccask.py: фиксируют его поведение как есть.

ccask.py запускается целиком через runpy (как хук), API подменён.
"""

import contextlib
import io
import json
import os
import runpy
import sys
import threading
import time
import unittest
from unittest import mock

from fake_telegram import PROJECT, TelegramTestCase

CCASK = str(PROJECT / "ccask.py")

QUESTION = {"question": "Какой вариант?", "header": "Выбор",
            "options": [{"label": "Первый", "description": "раз"}, {"label": "Второй"}]}


def run_ccask(event, script=None):
    """Запустить ccask.py как хук. Возвращает (stdout, код выхода).

    Настоящий хук — отдельный процесс, и его лок снимается при выходе. Здесь он
    работает внутри теста, поэтому открытые им дескрипторы лока закрываем сами.
    """
    out = io.StringIO()
    code = 0
    me = threading.get_ident()
    real_open = os.open
    opened = []

    def tracking_open(p, *a, **kw):
        fd = real_open(p, *a, **kw)
        if threading.get_ident() == me and str(p).endswith(".ccask.lock"):
            opened.append(fd)
        return fd

    with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(event))), \
            mock.patch.object(os, "open", tracking_open), \
            contextlib.redirect_stdout(out):
        try:
            runpy.run_path(script or CCASK, run_name="__main__")
        except SystemExit as e:
            code = e.code or 0
        finally:
            for fd in opened:
                os.close(fd)
    return out.getvalue(), code


def ask_event(questions, cwd="/x/myproj"):
    return {"hook_event_name": "PreToolUse", "tool_name": "AskUserQuestion",
            "tool_input": {"questions": questions}, "cwd": cwd}


def nonce_of(payload):
    return payload["reply_markup"]["inline_keyboard"][0][0]["callback_data"].split(":")[0]


class CcaskCharacterization(TelegramTestCase):
    config_extra = {"wait_timeout_sec": 2}

    def go_away(self):
        (self.home / ".claude" / "hooks" / ".ccask-away").write_text(str(time.time() + 600))

    def test_not_away_does_nothing(self):
        out, code = run_ccask(ask_event([QUESTION]))
        self.outputs.append(out)
        self.assertEqual((out, code), ("", 0))
        self.assertEqual(self.tg.calls, [])

    def test_button_answer(self):
        self.go_away()
        self.tg.add_callback("stale:0")          # старый тап до запуска — пропускается
        self.tg.add_message("старый текст")      # и это тоже (drain)

        def tap(p):
            if "reply_markup" in p and p["reply_markup"]["inline_keyboard"]:
                nonce = nonce_of(p)
                self.tg.add_callback(nonce + ":0", message_id=77)
                self.tg.add_callback(nonce + ":-1")
                self.tg.add_callback(nonce + ":99")
                self.tg.add_callback(nonce + ":1")
        self.tg.on_send = tap

        out, code = run_ccask(ask_event([QUESTION]))
        self.outputs.append(out)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "allow",
            "updatedInput": {"answers": {"Какой вариант?": "Второй"}}}})
        sent = self.tg.sent[0]
        self.assertTrue(sent["text"].startswith("❓ myproj · Нужен ответ\n\nВыбор\n\nКакой вариант?"))
        self.assertIn("«Ответить»", sent["text"])
        self.assertEqual(sent["chat_id"], "42")
        self.assertEqual(self.tg.calls[0], ("getUpdates", {"offset": -1, "timeout": 0}))
        self.assertIn("answerCallbackQuery", self.tg.methods())

    def test_free_text_answer(self):
        self.go_away()
        self.tg.on_send = lambda p: self.tg.add_message("свой вариант", reply_to=self.tg.last_sent_message_id) \
            if "reply_markup" in p else None
        out, _ = run_ccask(ask_event([QUESTION]))
        self.outputs.append(out)
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["updatedInput"]["answers"],
                         {"Какой вариант?": "свой вариант"})

    def test_other_chat_ignored(self):
        self.go_away()

        def script(p):
            if "reply_markup" in p:
                self.tg.add_message("чужой", chat_id=777, reply_to=self.tg.last_sent_message_id)
                self.tg.add_callback(nonce_of(p) + ":0")
        self.tg.on_send = script
        out, _ = run_ccask(ask_event([QUESTION]))
        self.outputs.append(out)
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["updatedInput"]["answers"],
                         {"Какой вариант?": "Первый"})

    def test_nonowner_in_matching_chat_cannot_answer_or_receive_ack(self):
        self.go_away()
        self.tg.add_message("queued text", from_id=777)
        self.tg.add_callback("route:menu:0", from_id=777)

        def script(p):
            if "reply_markup" in p:
                self.tg.add_message("untrusted answer", from_id=777,
                                    reply_to=self.tg.last_sent_message_id)
                self.tg.add_callback(nonce_of(p) + ":0", from_id=777)
                self.tg.add_callback(nonce_of(p) + ":1")
        self.tg.on_send = script
        seen = self.home / ".config" / "ccask" / "seen.json"
        seen.write_text(json.dumps({"test-project": time.time()}))
        out, _ = run_ccask(ask_event([QUESTION]))
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["updatedInput"]["answers"],
                         {"Какой вариант?": "Второй"})
        self.assertEqual(len(self.tg.payloads("answerCallbackQuery")), 1)
        self.assertEqual(list(seen.with_name("spool").glob("*.json")), [])

    def test_failed_drain_falls_back_without_sending_and_can_retry(self):
        self.go_away()
        event = dict(ask_event([QUESTION]), session_id="test-session", tool_use_id="test-tool")
        self.tg.add_message("older queued message", reply_to=77)
        self.tg.get_errors = ["net"]
        self.assertEqual(run_ccask(event), ("", 0))
        self.assertEqual(self.tg.methods(), ["getUpdates"])

        self.tg.on_send = lambda p: self.tg.add_callback(nonce_of(p) + ":0")
        out, _ = run_ccask(event)
        self.outputs.append(out)
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["updatedInput"]["answers"],
                         {"Какой вариант?": "Первый"})

    def test_malformed_drain_falls_back_without_sending(self):
        self.go_away()
        with mock.patch.object(self.tg, "api_getUpdates", return_value=None):
            self.assertEqual(run_ccask(ask_event([QUESTION])), ("", 0))
        self.assertEqual(self.tg.methods(), ["getUpdates"])

    def test_stop_mirror(self):
        self.go_away()
        out, code = run_ccask({"hook_event_name": "Stop", "cwd": "/x/p",
                               "last_assistant_message": "готово"})
        self.outputs.append(out)
        self.assertEqual((out, code), ("", 0))
        self.assertEqual(self.tg.sent, [{"chat_id": "42", "text": "✅ p · Готово\n\nготово"}])
        self.assertEqual(self.tg.methods(), ["sendMessage"])


if __name__ == "__main__":
    unittest.main()
