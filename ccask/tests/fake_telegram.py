"""Поддельный Telegram Bot API для тестов: подменяет urllib.request.urlopen.

Повторяет то, что важно для дележа бота:
  * getUpdates с offset подтверждает (удаляет) всё, что раньше offset;
    offset < 0 оставляет только последние |offset|;
  * как у настоящего Telegram, новый getUpdates, пришедший, пока идёт другой,
    обрывает СТАРЫЙ: тот получает HTTP 409, новый работает дальше. Каждый такой
    случай считается в conflicts.
Чего фейк НЕ доказывает: реальные тайминги сети, поведение Telegram при
>100 апдейтах, точный текст ошибок, наличие reply_to_message в каждом апдейте.
"""

import io
import json
import os
import pathlib
import signal
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

PROJECT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))

TOKEN = "123456:FAKE-TOKEN-must-never-be-printed"
CHAT = 42
OTHER_CHAT = 777


def http_error(code):
    return urllib.error.HTTPError("https://telegram.invalid", code, "err", {}, None)


class FakeTelegram:
    def __init__(self):
        self.lock = threading.RLock()
        self.updates = []           # ещё не подтверждённые
        self.next_id = 1000
        self.next_msg = 1
        self.calls = []             # (method, payload)
        self.sent = []              # payload'ы sendMessage
        self.conflicts = 0
        self.active = None          # текущий незавершённый getUpdates
        self.terminated = set()
        self.poll_wait = 0.05       # сколько «висит» long-poll без новостей
        self.on_send = None         # fn(payload) — сценарий реакции на sendMessage
        self.fail_confirm = False   # уронить короткий getUpdates(timeout=0) с offset>0
        self.fail_send_at = None    # номер sendMessage (с 0), на котором упасть
        self.send_error = 400
        self.get_error_always = None  # код HTTP: пока задан, КАЖДЫЙ getUpdates падает с ним
        self.fail_menu = False      # уронить setMyCommands
        self.get_errors = []        # очередь ошибок для getUpdates: код HTTP или "net"
        self.pid = os.getpid()
        self.journal = None         # файл: вызовы из дочернего процесса (fork)

    # --- сценарий ---
    def _push(self, upd):
        with self.lock:
            upd["update_id"] = self.next_id
            self.next_id += 1
            self.updates.append(upd)
            return upd["update_id"]

    def add_message(self, text=None, chat_id=CHAT, date=None, reply_to=None, from_id=None,
                    **extra):
        with self.lock:
            mid = self.next_msg
            self.next_msg += 1
        msg = {"message_id": mid, "date": int(date if date is not None else time.time()),
               "chat": {"id": chat_id, "type": "private"},
               "from": {"id": from_id if from_id is not None else chat_id}}
        if text is not None:
            msg["text"] = text
        if reply_to is not None:
            msg["reply_to_message"] = {"message_id": reply_to, "text": "..."}
        msg.update(extra)
        return self._push({"message": msg})

    @property
    def last_sent_message_id(self):
        return 500 + len(self.sent) - 1 if self.sent else None

    def add_callback(self, data, chat_id=CHAT, from_id=None, message_id=None):
        with self.lock:
            if message_id is None:
                message_id = self.last_sent_message_id or 1
            return self._push({"callback_query": {
                "id": f"cb{self.next_id}", "data": data,
                "from": {"id": from_id if from_id is not None else chat_id},
                "message": {"message_id": message_id, "chat": {"id": chat_id}}}})

    def replay(self):
        """Перенести себе вызовы завершившегося дочернего процесса."""
        if not self.journal.exists():
            return
        for line in self.journal.read_text().splitlines():
            method, payload = json.loads(line)
            self.calls.append((method, payload))
            if method == "sendMessage":
                self.sent.append(payload)
        self.journal.unlink()

    def methods(self):
        return [m for m, _ in self.calls]

    def payloads(self, method):
        return [p for m, p in self.calls if m == method]

    # --- API ---
    def urlopen(self, req, timeout=None):
        method = req.full_url.rsplit("/", 1)[1]
        payload = json.loads(req.data or b"{}")
        with self.lock:
            self.calls.append((method, payload))
        if os.getpid() != self.pid and self.journal:     # родитель памяти ребёнка не видит
            with open(self.journal, "a") as f:
                f.write(json.dumps([method, payload]) + "\n")
        handler = getattr(self, "api_" + method)
        return io.BytesIO(json.dumps({"ok": True, "result": handler(payload)}).encode())

    def api_getUpdates(self, p):
        me = object()
        with self.lock:
            if self.get_error_always is not None:
                raise http_error(self.get_error_always)
            if self.get_errors:
                err = self.get_errors.pop(0)
                if err == "net":
                    raise urllib.error.URLError("network down")
                raise http_error(err)
            if self.active is not None:          # новый обрывает старый
                self.terminated.add(self.active)
                self.conflicts += 1
            self.active = me
        try:
            offset = p.get("offset")
            if self.fail_confirm and offset and offset > 0 and p.get("timeout") == 0:
                raise urllib.error.URLError("network down")
            with self.lock:
                if offset is not None:
                    if offset < 0:
                        self.updates = self.updates[offset:]
                    else:
                        self.updates = [u for u in self.updates if u["update_id"] >= offset]
                empty = not self.updates
            if empty and p.get("timeout", 0) > 0:
                time.sleep(self.poll_wait)       # «long-poll» без новостей
            with self.lock:
                if me in self.terminated:
                    self.terminated.discard(me)
                    raise http_error(409)
                return [json.loads(json.dumps(u)) for u in self.updates]
        finally:
            with self.lock:
                if self.active is me:
                    self.active = None

    def api_sendMessage(self, p):
        with self.lock:
            n = len(self.sent)
            self.sent.append(p)
            message_id = self.last_sent_message_id
        if self.fail_send_at is not None and n == self.fail_send_at:
            raise http_error(self.send_error)
        if self.on_send:
            self.on_send(p)
        return {"message_id": message_id}

    def api_editMessageText(self, p):
        return True

    def api_answerCallbackQuery(self, p):
        return True

    def api_setMyCommands(self, p):
        if self.fail_menu:
            raise http_error(500)
        return True

    def api_setChatMenuButton(self, p):
        return True

    def api_getMe(self, p):
        return {"username": "fake_bot"}


class TelegramTestCase(unittest.TestCase):
    """Временный HOME и конфиг, подменённый urlopen. Токен нигде не должен всплыть."""

    config_extra = {}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = pathlib.Path(self.tmp.name)
        (self.home / ".claude" / "hooks").mkdir(parents=True)
        self.config = self.home / ".config" / "ccask" / "config.json"
        self.config.parent.mkdir(parents=True)
        cfg = {"bot_token": TOKEN, "chat_id": str(CHAT), "wait_timeout_sec": 60,
               "auto_away_idle_min": 0}
        cfg.update(self.config_extra)
        self.config.write_text(json.dumps(cfg))
        env = mock.patch.dict(os.environ, {"HOME": str(self.home),
                                           "CCASK_CONFIG": str(self.config)})
        env.start()
        self.addCleanup(env.stop)
        self.tg = FakeTelegram()
        self.tg.journal = self.home / "child-calls.jsonl"
        patch = mock.patch.object(urllib.request, "urlopen", self.tg.urlopen)
        patch.start()
        self.addCleanup(patch.stop)
        real_fork = os.fork

        def fork_and_wait():
            """ccask.py шлёт зеркало из дочернего процесса: дождаться его и забрать вызовы."""
            pid = real_fork()
            if pid:
                deadline = time.time() + 30
                while os.waitpid(pid, os.WNOHANG) == (0, 0):
                    if time.time() > deadline:
                        os.kill(pid, signal.SIGKILL)
                        os.waitpid(pid, 0)
                        raise AssertionError("дочерний процесс не завершился")
                    time.sleep(0.01)
                self.tg.replay()
            return pid
        forking = mock.patch.object(os, "fork", fork_and_wait)
        forking.start()
        self.addCleanup(forking.stop)
        self.addCleanup(self.tmp.cleanup)
        self.outputs = []           # всё, что напечатано, — проверяется на токен

    def tearDown(self):
        for text in self.outputs:
            self.assertNotIn(TOKEN, text)
            self.assertNotIn("FAKE-TOKEN", text)
