#!/usr/bin/env python3
"""Хук Claude Code -> Telegram, когда пользователя нет за компьютером.

Один файл на три события (различаются по hook_event_name):
  * PreToolUse / AskUserQuestion — вопрос уходит кнопками в Telegram, ответ
    возвращается в Claude Code;
  * Stop — итоговое сообщение Claude за ход дублируется в Telegram (в одну сторону);
  * Notification — уведомление Claude Code дублируется в Telegram (в одну сторону).

«Нет за компьютером» — это одно из двух:
  * forced: включён вручную режим «я отошёл» (ccask_away.py on) и срок не истёк;
  * auto:   клавиатуру и мышь не трогали auto_away_idle_min минут (по умолчанию 30;
            0 — авто выключено; время простоя берётся у macOS через ioreg).
Иначе хук молча выходит, и всё идёт в терминал, как будто хука нет.

В режиме auto хук, пока ждёт ответа, следит за простоем: вернулся за компьютер —
вопрос сразу уходит в терминал. В режиме forced не следит: сказал «отошёл» — значит отошёл.

Хук так же молча уступает терминалу, если:
  * конфиг отсутствует или не заполнен;
  * очередь к боту не подошла до конца отведённого времени;
  * Telegram недоступен или ответа не было до конца отведённого времени.

Любая ошибка — тихий выход с кодом 0. Сломать сессию хук не может.
"""

import fcntl
import json
import os
import pathlib
import re
import subprocess
import sys
import time
import urllib.request

CONFIG = pathlib.Path(os.environ.get(
    "CCASK_CONFIG",
    pathlib.Path.home() / ".config" / "ccask" / "config.json",
))
LOCK = pathlib.Path.home() / ".claude" / "hooks" / ".ccask.lock"
AWAY = pathlib.Path.home() / ".claude" / "hooks" / ".ccask-away"
API = "https://telegram.invalid/bot{token}/{method}"  # Offline compatibility fixture.
IOREG = "/usr/sbin/ioreg"
POLL_CHUNK = 25          # секунд на один long-poll к Telegram
AUTO_POLL_CHUNK = 10     # то же в режиме auto: чтобы быстро заметить возвращение
BUTTON_LIMIT = 40        # максимум символов на подписи кнопки
AUTO_IDLE_MIN = 30       # минут простоя по умолчанию (auto_away_idle_min)
RETURN_IDLE_SEC = 60     # простой меньше этого — вернулся за компьютер
MIRROR_TIMEOUT = 10      # секунд на отправку зеркального сообщения
TG_LIMIT = 4096          # максимум символов в сообщении Telegram (считает в UTF-16)
ELLIPSIS = "…"           # ставится в конце обрезанного сообщения
TRANSCRIPT_TAIL = 200 * 1024   # сколько байт с конца транскрипта читать

FORCED = "forced"
AUTO = "auto"


def bail():
    """Отдать вопрос терминалу."""
    sys.exit(0)


class Returned(Exception):
    """Пользователь вернулся за компьютер, пока хук ждал."""


def idle_seconds():
    """Сколько секунд не трогали клавиатуру и мышь (macOS). None — узнать не удалось."""
    try:
        out = subprocess.run(
            [IOREG, "-c", "IOHIDSystem"],
            capture_output=True, text=True, timeout=3,
        ).stdout
        found = re.findall(r'"HIDIdleTime"\s*=\s*(\d+)', out)
        return min(int(ns) for ns in found) / 1e9
    except Exception:
        return None


def auto_threshold_sec(cfg):
    """Порог простоя для режима auto в секундах; 0 — авто выключено."""
    try:
        minutes = float(cfg.get("auto_away_idle_min", AUTO_IDLE_MIN))
    except Exception:
        minutes = AUTO_IDLE_MIN
    return minutes * 60 if minutes > 0 else 0


def forced_away():
    """True, если пользователь сказал, что отошёл, и срок ещё не истёк."""
    try:
        until = float(AWAY.read_text().strip())
    except Exception:
        return False
    if until < time.time():
        AWAY.unlink(missing_ok=True)
        return False
    return True


def away_state(cfg):
    """FORCED, AUTO или None (за компьютером)."""
    if forced_away():
        return FORCED
    threshold = auto_threshold_sec(cfg)
    if threshold:
        idle = idle_seconds()
        if idle is not None and idle >= threshold:
            return AUTO
    return None


def came_back():
    """True, если клавиатуру или мышь только что трогали."""
    idle = idle_seconds()
    return idle is not None and idle < RETURN_IDLE_SEC


def never():
    return False


def wait_for_lock(fd, deadline, should_abort=never):
    """Ждёт своей очереди к боту: говорить с ним может только один хук за раз."""
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            if time.time() >= deadline or should_abort():
                return False
            time.sleep(2)


def clip(text, limit=TG_LIMIT):
    """Обрезать под лимит Telegram: начало остаётся, в конце «…»."""
    raw = text.encode("utf-16-le", errors="surrogatepass")
    if len(raw) <= limit * 2:
        return text
    return raw[: (limit - 1) * 2].decode("utf-16-le", errors="ignore") + ELLIPSIS


class Bot:
    def __init__(self, token, chat_id, poll_chunk=POLL_CHUNK):
        self.token = token
        self.chat_id = chat_id
        self.poll_chunk = poll_chunk
        self.offset = None

    def call(self, method, payload, timeout):
        req = urllib.request.Request(
            API.format(token=self.token, method=method),
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.load(resp)

    def send(self, text, keyboard=None, timeout=20):
        payload = {"chat_id": self.chat_id, "text": text}
        if keyboard:
            payload["reply_markup"] = {"inline_keyboard": keyboard}
        return self.call("sendMessage", payload, timeout)["result"]["message_id"]

    def edit(self, message_id, text, keyboard=None):
        payload = {
            "chat_id": self.chat_id,
            "message_id": message_id,
            "text": text,
            "reply_markup": {"inline_keyboard": keyboard or []},
        }
        try:
            self.call("editMessageText", payload, 20)
        except Exception:
            pass

    def ack(self, callback_id):
        try:
            self.call("answerCallbackQuery", {"callback_query_id": callback_id}, 10)
        except Exception:
            pass

    def drain(self):
        """Пропустить всё, что накопилось до запуска, чтобы не поймать старый тап."""
        try:
            res = self.call("getUpdates", {"offset": -1, "timeout": 0}, 20)["result"]
            if res:
                self.offset = res[-1]["update_id"] + 1
        except Exception:
            pass

    def poll(self, deadline, should_abort=never):
        """Отдаёт апдейты из нашего чата, пока не истечёт дедлайн.

        Перед каждым заходом спрашивает should_abort(); если да — бросает Returned.
        """
        while time.time() < deadline:
            if should_abort():
                raise Returned()
            window = min(self.poll_chunk, max(1, int(deadline - time.time())))
            payload = {"timeout": window}
            if self.offset is not None:
                payload["offset"] = self.offset
            try:
                res = self.call("getUpdates", payload, window + 15)["result"]
            except Exception:
                time.sleep(3)
                continue
            for upd in res:
                self.offset = upd["update_id"] + 1
                chat = (
                    upd.get("callback_query", {}).get("message", {}).get("chat")
                    or upd.get("message", {}).get("chat")
                    or {}
                )
                if str(chat.get("id")) != str(self.chat_id):
                    continue          # чужой чат — игнорируем молча
                yield upd


def render(question, chosen, project):
    """Текст сообщения с вопросом и списком вариантов."""
    lines = [f"📁 {project}", ""] if project else []
    if question.get("header"):
        lines.append(f"❓ {question['header']}")
        lines.append("")
    lines.append(question["question"])
    lines.append("")
    for i, opt in enumerate(question["options"]):
        lines.append(f"{'☑' if i in chosen else '·'} {opt['label']}")
        if opt.get("description"):
            lines.append(f"   {opt['description']}")
    lines.append("")
    if question.get("multiSelect"):
        lines.append("Можно отметить несколько и нажать «Готово».")
    lines.append("✍️ Или не выбирай из этих — напиши свой вариант ответом на сообщение.")
    return "\n".join(lines)


def keyboard_for(question, nonce, chosen):
    rows = []
    for i, opt in enumerate(question["options"]):
        label = opt["label"]
        if len(label) > BUTTON_LIMIT:
            label = label[: BUTTON_LIMIT - 1] + "…"
        if question.get("multiSelect"):
            label = ("☑ " if i in chosen else "☐ ") + label
        rows.append([{"text": label, "callback_data": f"{nonce}:{i}"}])
    if question.get("multiSelect"):
        rows.append([{"text": "✅ Готово", "callback_data": f"{nonce}:done"}])
    return rows


def ask(bot, question, deadline, project, should_abort=never):
    """Задать один вопрос. Возвращает строку-ответ или None, если не дождались."""
    nonce = os.urandom(4).hex()
    chosen = set()
    options = question["options"]
    msg_id = bot.send(render(question, chosen, project), keyboard_for(question, nonce, chosen))

    def finish(text):
        bot.edit(msg_id, f"{question['question']}\n\n➡️ {text}")
        return text

    try:
        for upd in bot.poll(deadline, should_abort):
            if "message" in upd:
                text = (upd["message"].get("text") or "").strip()
                if text:
                    return finish(text)
                continue

            cq = upd.get("callback_query")
            if not cq:
                continue
            data = cq.get("data", "")
            bot.ack(cq["id"])
            if not data.startswith(nonce + ":"):
                continue                    # тап по чужому или старому вопросу
            key = data.split(":", 1)[1]

            if key == "done":
                if not chosen:
                    continue
                return finish(", ".join(options[i]["label"] for i in sorted(chosen)))

            idx = int(key)
            if not question.get("multiSelect"):
                return finish(options[idx]["label"])
            chosen.symmetric_difference_update({idx})
            bot.edit(msg_id, render(question, chosen, project), keyboard_for(question, nonce, chosen))
    except Returned:
        bot.edit(msg_id, f"{question['question']}\n\n⌨️ Ты вернулся за компьютер — вопрос ушёл в терминал.")
        return None

    bot.edit(msg_id, f"{question['question']}\n\n⌛️ Время вышло — вопрос ушёл в терминал.")
    return None


def answer_questions(bot, questions, project, wait, should_abort):
    """PreToolUse: задать вопросы в Telegram и вернуть ответы в Claude Code."""
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = os.open(str(LOCK), os.O_CREAT | os.O_RDWR, 0o600)
    if not wait_for_lock(lock_fd, time.time() + wait, should_abort):
        bail()                          # очередь так и не подошла (или вернулся)

    # свой час начинается, когда подошла очередь, а не когда встали в неё
    deadline = time.time() + wait

    bot.drain()

    answers = {}
    for question in questions:
        answer = ask(bot, question, deadline, project, should_abort)
        if answer is None:
            bail()                      # не дождались — весь вопрос в терминал
        answers[question["question"]] = answer

    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
            "updatedInput": {"answers": answers},
        }
    }, ensure_ascii=False))


def block_text(content):
    """Текст из message.content: это либо строка, либо список блоков."""
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts = [b.get("text", "") for b in content
             if isinstance(b, dict) and b.get("type") == "text"
             and isinstance(b.get("text"), str)]
    return "\n\n".join(p.strip() for p in parts if p.strip())


def last_assistant_text(path):
    """Последний текст Claude за текущий ход из транскрипта (JSONL). '' — не нашли."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            start = max(0, size - TRANSCRIPT_TAIL)
            f.seek(start)
            lines = f.read().decode("utf-8", errors="replace").splitlines()
    except Exception:
        return ""
    if start > 0:
        lines = lines[1:]               # первая строка хвоста почти наверняка обрезана
    for line in reversed(lines):
        try:
            rec = json.loads(line)
            if not isinstance(rec, dict) or rec.get("isSidechain"):
                continue                # служебное или реплики субагента
            kind = rec.get("type")
            text = block_text((rec.get("message") or {}).get("content"))
        except Exception:
            continue                    # битая строка — пропускаем
        if kind == "assistant" and text:
            return text
        if kind == "user" and text:
            return ""                   # дошли до реплики пользователя — в этом ходе текста не было
    return ""


def with_header(project, body):
    return f"📁 {project}\n\n{body}" if project else body


def mirror(bot, text):
    """Одностороннее зеркало: только sendMessage, без очереди и без ожидания."""
    bot.send(clip(text), timeout=MIRROR_TIMEOUT)


def main():
    try:
        event = json.load(sys.stdin)
    except Exception:
        bail()
    if not isinstance(event, dict):
        bail()
    kind = event.get("hook_event_name") or ("PreToolUse" if "tool_name" in event else "")

    # дешёвые проверки — до чтения конфига и запуска ioreg
    questions = []
    if kind == "PreToolUse":
        if event.get("tool_name") != "AskUserQuestion":
            bail()
        questions = event.get("tool_input", {}).get("questions") or []
        if not questions:
            bail()
    elif kind == "Notification":
        if event.get("notification_type") == "idle_prompt":
            bail()                      # то же самое уже прислал Stop
    elif kind != "Stop":
        bail()                          # незнакомое событие

    try:
        cfg = json.loads(CONFIG.read_text())
    except Exception:
        bail()
    token = cfg.get("bot_token", "").strip()
    chat_id = str(cfg.get("chat_id", "")).strip()
    if not token or ":" not in token or not chat_id:
        bail()

    mode = away_state(cfg)
    if not mode:
        bail()                          # за компьютером — всё в терминале

    project = os.path.basename(str(event.get("cwd") or "").rstrip("/"))

    if kind == "PreToolUse":
        auto = mode == AUTO             # сам сказал «отошёл» — за простоем не следим
        bot = Bot(token, chat_id, AUTO_POLL_CHUNK if auto else POLL_CHUNK)
        answer_questions(bot, questions, project, cfg.get("wait_timeout_sec", 3600),
                         came_back if auto else never)
        return

    if kind == "Stop":
        text = event.get("last_assistant_message")
        text = text.strip() if isinstance(text, str) else ""
        if not text and event.get("transcript_path"):
            text = last_assistant_text(os.path.expanduser(str(event["transcript_path"])))
        if not text:
            bail()
        mirror(Bot(token, chat_id), with_header(project, text))
    else:
        text = event.get("message")
        text = text.strip() if isinstance(text, str) else ""
        if not text:
            bail()
        mirror(Bot(token, chat_id), with_header(project, f"🔔 {text}"))


try:
    main()
except SystemExit:
    raise
except Exception:
    bail()
