#!/usr/bin/env python3
"""Хук Claude Code -> Telegram.

Один файл на три события (различаются по hook_event_name):
  * PreToolUse / AskUserQuestion — вопрос уходит кнопками в Telegram, ответ
    возвращается в Claude Code;
  * Stop — итоговое сообщение Claude за ход дублируется в Telegram (в одну сторону);
  * Notification — запрос ввода от Claude Code отображается в Telegram (в одну сторону).

«Нет за компьютером» — это одно из двух:
  * forced: включён вручную режим «я отошёл» (ccask_away.py on) и срок не истёк;
  * auto:   клавиатуру и мышь не трогали auto_away_idle_min минут (по умолчанию 30;
            0 — авто выключено; время простоя берётся у macOS через ioreg).
Иначе вопрос идёт в терминал, как будто хука нет.

Зеркала Stop и Notification сессии с живой регистрацией мода ccask-bridge при включённых
уведомлениях (по умолчанию; notify.json рядом с конфигом, переключает /notify в боте)
уходят всегда. При выключенных, а также из сессии без регистрации (разовый claude -p,
сессия без мода) — только когда пользователя нет за компьютером. Отправляет зеркало отсоединённый
дочерний процесс: хук возвращается сразу, и без сети ход не задерживается.

Ход, начатый сообщением из Telegram (так отметил мод ccask-bridge этой сессии), — тоже
«нет за компьютером», как forced: вопросы и уведомления идут в Telegram. А Stop в таком
ходе и сразу после него молчит: ответ отправит сам мод.

В режиме auto хук, пока ждёт ответа, следит за простоем: вернулся за компьютер —
вопрос сразу уходит в терминал. В режиме forced не следит: сказал «отошёл» — значит отошёл.

Хук так же молча уступает терминалу, если:
  * конфиг отсутствует или не заполнен;
  * очередь к боту не подошла до конца отведённого времени;
  * Telegram недоступен или ответа не было до конца отведённого времени.

Любая ошибка — тихий выход с кодом 0. Сломать сессию хук не может.
"""

from contextlib import closing
import fcntl
import hashlib
import json
import os
import pathlib
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request

import ccask_common as common
from telegram_content import DEFAULT_TITLE, _body, decision_text, format_notification, public_item, safe_title

CONFIG = common.config_path()
LOCK = common.shared_lock_path()
# ccask_listen.py: где регистрируются слушатели и куда им передавать чужие апдейты
LISTENERS = CONFIG.parent / "listeners"
SPOOL = CONFIG.parent / "spool"
SEEN = CONFIG.parent / "seen.json"
SESSIONS = CONFIG.parent / "sessions"     # регистрации мода ccask-bridge
SENT = CONFIG.parent / "sent.json"        # кто отправил сообщение (для ответов-реплаев)
NOTIFY = CONFIG.parent / "notify.json"    # {"on": false} — уведомления выключены (/notify off)
EVENTS = CONFIG.parent / "hook-events.sqlite3"
EVENT_LIMIT = 4096
SENT_TTL = 3 * 24 * 3600
SESSION_LIVE = 60         # как в ccask_common.py: мод отмечается чаще
LISTENER_GRACE = 15 * 60  # слушатель ушёл недавно — скоро вернётся, его апдейты не выбрасывать
VERSION = "ccask 3.1 (2026-12-26)"
AWAY = common.bridge_home() / ".claude" / "hooks" / ".ccask-away"
API = "https://api.telegram.org/bot{token}/{method}"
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
ACTIONABLE_NOTIFICATIONS = {"elicitation_dialog", "elicitation_url_dialog"}
REJECTED_SEND_CODES = {400, 401, 403, 404, 413, 414, 429}
AUTOMATIC_INPUT = re.compile(
    r"<(task-notification|local-command-(?:stdout|stderr|caveat)|command-(?:name|message|args)|"
    r"system-reminder|hook-(?:output|feedback))\b[^>]*>.*?(?:</\1\s*>|\Z)", re.I | re.S,
)

FORCED = "forced"
AUTO = "auto"


def bail():
    """Отдать вопрос терминалу."""
    sys.exit(0)


class Returned(Exception):
    """Пользователь вернулся за компьютер, пока хук ждал."""


class MessageRejected(Exception):
    """Telegram подтвердил, что сообщение не принято."""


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


def notify_on():
    """Включены ли уведомления. Нет файла или любая ошибка — включены."""
    try:
        return json.loads(NOTIFY.read_text())["on"] is not False
    except Exception:
        return True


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


def proc_start(pid):
    """Время запуска процесса (как в ccask_common.py). None — узнать не удалось."""
    try:
        with open(f"/proc/{int(pid)}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[19]
    except Exception:
        pass
    try:
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(int(pid))],
                             capture_output=True, text=True, timeout=3).stdout.strip()
        return out or None
    except Exception:
        return None


def registration_live(info):
    """pid жив, и это тот же процесс, что регистрировался (совпало время запуска)."""
    if not isinstance(info, dict) or "start" not in info:
        return False
    try:
        os.kill(int(info["pid"]), 0)
    except PermissionError:
        pass
    except Exception:
        return False
    if info["start"] is None:
        return True
    now = proc_start(info["pid"])
    return now is None or now == info["start"]


def listeners_running():
    """Слушает ли кто-то ccask_listen.py: живая регистрация или слушатель, ушедший
    не больше LISTENER_GRACE назад (он выходит после каждого сообщения и запускается
    снова). Мёртвые регистрации удаляются. Никого — всё как раньше."""
    found = False
    try:
        for reg in LISTENERS.glob("*.json"):
            try:
                info = json.loads(reg.read_text())
            except Exception:
                info = None
            if registration_live(info):
                found = True
            else:
                reg.unlink(missing_ok=True)
    except Exception:
        pass
    if found:
        return True
    try:
        seen = json.loads(SEEN.read_text())
        return any(isinstance(t, (int, float)) and t > time.time() - LISTENER_GRACE
                   for t in seen.values())
    except Exception:
        return False


def spool(upd):
    """Отдать слушателям апдейт, который вопросу не нужен (текст до вопроса, тап «Кому?»)."""
    try:
        SPOOL.mkdir(parents=True, exist_ok=True, mode=0o700)
        uid = int(upd["update_id"])
        tmp = SPOOL / f".{uid}.{os.getpid()}.tmp"
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(upd, f, ensure_ascii=False)
        os.replace(tmp, SPOOL / f"{uid}.json")
    except Exception:
        pass


def from_owner(upd, chat_id):
    message = upd.get("message")
    sender = message.get("from") if isinstance(message, dict) else None
    callback = upd.get("callback_query")
    if isinstance(callback, dict):
        message = callback.get("message")
        sender = callback.get("from")
    chat = message.get("chat") if isinstance(message, dict) else None
    return (isinstance(chat, dict) and isinstance(sender, dict)
            and str(chat.get("id")) == str(chat_id) == str(sender.get("id")))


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
        try:
            response = self.call("sendMessage", payload, timeout)
        except urllib.error.HTTPError as exc:
            if exc.code in REJECTED_SEND_CODES:
                raise MessageRejected() from exc
            raise
        if response.get("ok") is False:
            raise MessageRejected()
        return response["result"]["message_id"]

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
        """Пропустить всё, что накопилось до запуска, чтобы не поймать старый тап.

        Если слушают ccask_listen.py, накопившиеся тексты и тапы «Кому?» из нашего
        чата не выбрасываются, а передаются им через SPOOL.
        """
        listening = listeners_running()
        payload = {"timeout": 0} if listening else {"offset": -1, "timeout": 0}
        response = self.call("getUpdates", payload, 20)
        updates = response.get("result")
        if response.get("ok") is not True or not isinstance(updates, list):
            raise ValueError("Telegram getUpdates failed before the question")
        if listening:
            for upd in updates:
                if not from_owner(upd, self.chat_id):
                    continue
                if "message" in upd or str(
                        upd.get("callback_query", {}).get("data", "")).startswith("route:"):
                    spool(upd)
        if updates:
            self.offset = updates[-1]["update_id"] + 1

    def confirm(self):
        """Подтвердить Telegram'у прочитанное, чтобы слушатель не принял ответ на вопрос
        за новое сообщение. Только когда слушатели есть: иначе всё как раньше."""
        if self.offset is None or not listeners_running():
            return
        try:
            self.call("getUpdates", {"offset": self.offset, "timeout": 0}, 20)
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
                if from_owner(upd, self.chat_id):
                    yield upd


def render(question, chosen, project):
    """Текст сообщения с вопросом и списком вариантов."""
    lines = []
    if isinstance(question.get("header"), str) and question["header"]:
        lines.append(question["header"])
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
    lines.append("✍️ Свой вариант отправь через «Ответить» именно на это сообщение.")
    return format_notification(project, "decision", "\n".join(lines), provider="Claude")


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


# Должны совпадать с COMMAND_RE и FORWARD_KEYS в ccask_listen.py (этот файл от него не зависит).
COMMAND_RE = re.compile(r"\s*/(?:(sessions|session|chats|chat|status|help|start|s)(?:@\S+)?"
                        r"|(notify)(?:@\S+)?(?:\s+(.*?))?)\s*$", re.I | re.S)
FORWARD_KEYS = ("forward_origin", "forward_from", "forward_from_chat",
                "forward_sender_name", "forward_date", "via_bot")


def close_question(bot, msg_id, project, question, icon, status, answer=""):
    title = safe_title(project)
    if title == DEFAULT_TITLE:
        title = "Чат Claude"
    prompt, _ = _body(question["question"], question=True)
    answer, _ = _body(answer, question=True)
    text = f"{icon} {title} · {status}"
    if prompt:
        text += f"\n\n{prompt}"
    if answer:
        text += f"\n\n➡️ {answer}"
    bot.edit(msg_id, clip(text))


def ask(bot, question, deadline, project, should_abort=never, claim=()):
    """Задать один вопрос. Возвращает строку-ответ или None, если не дождались."""
    nonce = os.urandom(4).hex()
    chosen = set()
    options = question["options"]
    option_indices = {str(i): i for i in range(len(options))}
    try:
        msg_id = bot.send(render(question, chosen, project), keyboard_for(question, nonce, chosen))
    except MessageRejected:
        release_event(claim)
        raise

    def finish(text):
        close_question(bot, msg_id, project, question, "✅", "Ответ принят", text)
        return text

    try:
        for upd in bot.poll(deadline, should_abort):
            message = upd.get("message")
            if isinstance(message, dict):
                raw_text = message.get("text")
                text = raw_text.strip() if isinstance(raw_text, str) else ""
                reply = message.get("reply_to_message")
                forwarded = any(k in message for k in FORWARD_KEYS)
                if (text and not forwarded and not COMMAND_RE.match(text)
                        and isinstance(reply, dict) and reply.get("message_id") == msg_id):
                    return finish(text)
                if (text or forwarded) and listeners_running():
                    spool(upd)
                continue

            cq = upd.get("callback_query")
            if not cq:
                continue
            data = cq.get("data")
            bot.ack(cq["id"])
            if not isinstance(data, str):
                continue
            if data.startswith("route:"):
                if listeners_running():
                    spool(upd)              # тап по «Кому?» слушателя — отдать ему
                continue
            prefix, _, key = data.partition(":")
            if prefix != nonce or cq["message"].get("message_id") != msg_id:
                continue                    # тап по чужому или старому вопросу

            if key == "done":
                if not chosen:
                    continue
                return finish(", ".join(options[i]["label"] for i in sorted(chosen)))

            idx = option_indices.get(key)
            if idx is None:
                continue
            if not question.get("multiSelect"):
                return finish(options[idx]["label"])
            chosen.symmetric_difference_update({idx})
            bot.edit(msg_id, render(question, chosen, project), keyboard_for(question, nonce, chosen))
    except Returned:
        close_question(bot, msg_id, project, question, "⌨️", "Вопрос передан в терминал")
        return None

    close_question(bot, msg_id, project, question, "⌛️", "Время вышло. Вопрос передан в терминал")
    return None


def answer_questions(bot, questions, project, wait, should_abort, claim):
    """PreToolUse: задать вопросы в Telegram и вернуть ответы в Claude Code."""
    try:
        LOCK.parent.mkdir(parents=True, exist_ok=True)
        lock_fd = os.open(str(LOCK), os.O_CREAT | os.O_RDWR, 0o600)
        acquired = wait_for_lock(lock_fd, time.time() + wait, should_abort)
    except OSError:
        release_event(claim)
        raise
    if not acquired:
        release_event(claim)
        bail()                          # очередь так и не подошла (или вернулся)

    # свой час начинается, когда подошла очередь, а не когда встали в неё
    deadline = time.time() + wait

    try:
        bot.drain()
    except Exception:
        release_event(claim)
        raise

    answers = {}
    for question in questions:
        answer = ask(bot, question, deadline, project, should_abort, claim)
        claim = ()                      # вопрос уже показан; повторно первый больше не отправляем
        if answer is None:
            bail()                      # не дождались — весь вопрос в терминал
        answers[question["question"]] = answer

    bot.confirm()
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


def field(obj, *keys):
    for key in keys:
        value = obj.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def secondary(record):
    path = record.get("transcript_path") or record.get("transcriptPath")
    if isinstance(path, str):
        path = pathlib.PurePath(path)
        if "subagents" in path.parts or path.name.startswith("agent-"):
            return True
    return bool(record.get("isSidechain") or record.get("is_sidechain") or any(
        record.get(key) for key in (
            "agent_id", "agentId", "agent_transcript_path", "agentTranscriptPath",
            "subagent_id", "subagentId", "parent_session_id", "parentSessionId",
            "parent_agent_id", "parentAgentId",
        )
    ))


def transcript_turn(event, direct):
    """Последний видимый ход, ключ хода и признак фонового запуска."""
    prompt_id = field(event, "prompt_id", "promptId", "turn_id", "turnId")
    session = field(event, "session_id", "sessionId")
    path = field(event, "transcript_path", "transcriptPath")
    if not path:
        return "", "", False
    try:
        with open(os.path.expanduser(path), "rb") as f:
            f.seek(0, os.SEEK_END)
            start = max(0, f.tell() - TRANSCRIPT_TAIL)
            f.seek(start)
            if start:
                f.readline()
            lines = f.read(TRANSCRIPT_TAIL).splitlines()
    except OSError:
        return "", "", False

    final, message_id, child_echo = "", "", False
    for line in reversed(lines):
        try:
            rec = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(rec, dict) or rec.get("type") not in {"user", "assistant"}:
            continue
        message = rec.get("message")
        if not isinstance(message, dict):
            continue
        text = block_text(message.get("content"))
        other = field(rec, "sessionId", "session_id")
        if not public_item(rec) or secondary(rec) or (session and other and session != other):
            child_echo |= bool(direct and text == direct)
            continue
        record_prompt = field(rec, "prompt_id", "promptId", "turn_id", "turnId")
        if prompt_id and record_prompt and prompt_id != record_prompt:
            break                   # транскрипт может отставать от данных хука
        if rec["type"] == "assistant" and not final:
            content = message.get("content")
            invoked_tool = isinstance(content, list) and any(
                isinstance(block, dict) and block.get("type") == "tool_use" for block in content
            )
            is_final = not rec.get("isMeta") and not invoked_tool and message.get("stop_reason") in (
                None, "end_turn", "stop_sequence",
            )
            if text and (not direct or text == direct):
                if is_final:
                    final, message_id = text, field(message, "id") or field(rec, "uuid")
                elif direct and (not prompt_id or record_prompt == prompt_id):
                    child_echo = True
        elif rec["type"] == "user" and text:
            human = not rec.get("isMeta") and bool(AUTOMATIC_INPUT.sub("", text).strip())
            if direct and not final:
                same_prompt = bool(prompt_id and record_prompt == prompt_id)
                return "", "", child_echo or (same_prompt and not human)
            if not human and (not prompt_id or record_prompt == prompt_id or direct):
                return "", "", True
            identity = record_prompt or field(rec, "uuid", "timestamp") or message_id
            return final, identity, child_echo and not final
    return final, message_id, child_echo and not final


def claim_event(event, kind, identity, text):
    """Устойчивый к параллельным хукам захват. В базе только хэши."""
    session = field(event, "session_id", "sessionId", "transcript_path", "transcriptPath")
    if not session:
        return ()                     # старый хук без метаданных не связываем с чужой сессией
    if kind == "PreToolUse":
        tool = field(event, "tool_use_id", "toolUseId")
        if tool:
            identity = tool
    digest = hashlib.sha256(text.encode("utf-8", errors="surrogatepass")).hexdigest()
    parts = [session, kind, identity]
    if identity and kind == "Notification":
        parts.extend([field(event, "notification_type"), digest])
    elif identity and kind == "PreToolUse" and not tool:
        parts.append(digest)
    key = hashlib.sha256(json.dumps(parts).encode()).hexdigest()
    marker = "" if identity else digest
    now = time.time()
    fd = os.open(EVENTS, os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb") as f:
        if os.fstat(f.fileno()).st_mode & 0o077:
            raise ValueError("Состояние уведомлений должно быть приватным")
    with closing(sqlite3.connect(EVENTS, timeout=2)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS events (key TEXT UNIQUE, digest TEXT NOT NULL, at REAL NOT NULL)")
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute("SELECT digest,at FROM events WHERE key=?", (key,)).fetchone()
        if previous is not None and previous[0] == marker and (identity or now - previous[1] < SESSION_LIVE):
            return None
        claim = (key, marker, now)
        db.execute("INSERT OR REPLACE INTO events VALUES (?,?,?)", claim)
        db.execute("DELETE FROM events WHERE rowid <= (SELECT max(rowid) FROM events) - ?", (EVENT_LIMIT,))
    return claim


def release_event(claim):
    if claim:
        with closing(sqlite3.connect(EVENTS, timeout=2)) as db, db:
            db.execute("DELETE FROM events WHERE key=? AND digest=? AND at=?", claim)


def question_body(questions):
    text = decision_text(questions)
    if text is None:
        return None
    for question in questions:
        options = question.get("options")
        if not isinstance(question.get("question"), str) or not isinstance(options, list) or any(
            not isinstance(option, dict) or not isinstance(option.get("label"), str) for option in options
        ):
            return None
        for value in [question["question"], *(option["label"] for option in options)]:
            visible, omitted = _body(value, question=True)
            if not visible or omitted:
                return None          # кнопка содержит исходную подпись
    return text


def mirror(bot, text):
    """Одностороннее зеркало: только sendMessage, без очереди и без ожидания."""
    return bot.send(clip(text), timeout=MIRROR_TIMEOUT)


def mirror_detached(bot, text, event, project, claim):
    """mirror() и remember() в отсоединённом дочернем процессе, чтобы хук вернулся сразу.
    fork не вышел — всё в этом процессе."""
    try:
        pid = os.fork()
    except OSError:
        pid = None
    if pid:
        return
    try:
        if pid == 0:
            try:
                os.setsid()
                null = os.open(os.devnull, os.O_RDWR)
                for fd in (0, 1, 2):        # иначе Claude Code ждал бы закрытия его каналов
                    os.dup2(null, fd)
            except OSError:
                release_event(claim)
                return
        try:
            message_id = mirror(bot, text)
        except MessageRejected:
            release_event(claim)
            return
        remember(message_id, event, project)
    finally:
        if pid == 0:
            os._exit(0)


def registration(event):
    """Регистрация этой сессии, если её мод жив; иначе {} — всё как без мода."""
    try:
        info = json.loads((SESSIONS / f"{event['session_id']}.json").read_text())
        return info if abs(time.time() - info["heartbeat"]) <= SESSION_LIVE else {}
    except Exception:
        return {}


def telegram_turn(event, grace=False):
    """Идёт ход, начатый из Telegram. grace — считать и первые секунды после хода
    (tg_turn_until)."""
    info = registration(event)
    try:
        return info.get("tg_turn") is True or (
            grace and time.time() < info.get("tg_turn_until", 0))
    except Exception:
        return False


def one_line(info, field):
    """Поле регистрации одной строкой; "" — нет или не строка."""
    value = info.get(field)
    if not isinstance(value, str):
        return ""
    return " ".join(value.encode("utf-8", "ignore").decode().split())


def remember(message_id, event, project):
    """Записать в sent.json, чьё это сообщение: реплай на него уйдёт этой сессии.
    Формат и лок — как у record_sent в ccask_common.py. Лок занят — не ждём: на реплай
    бот спросит «Кому?». "mirror" — проект мог и не слушать Telegram."""
    try:
        info = registration(event)
        if info:
            entry = {"project": "s-" + str(event["session_id"])[:8]}
            title = one_line(info, "title")
            if title:
                entry["title"] = title
        else:
            name = re.sub(r"[^\w.-]", "_", project.strip())
            if not name.strip("."):
                return
            entry = {"project": "_" + name[1:] if name[0] == "." else name, "mirror": True}
        now = time.time()
        fd = os.open(str(SENT.with_name("sent.lock")), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                sent = json.loads(SENT.read_text())
            except Exception:
                sent = {}
            sent = {k: v for k, v in sent.items()
                    if isinstance(v, dict) and v.get("at", 0) > now - SENT_TTL}
            sent[str(message_id)] = dict(entry, at=now)
            tmp = SENT.with_name(f".sent.json.{os.getpid()}.tmp")
            out = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(out, "w") as f:
                json.dump(sent, f, ensure_ascii=False)
            os.replace(tmp, SENT)
        finally:
            os.close(fd)
    except Exception:
        pass


def main():
    if sys.argv[1:2] == ["--version"]:
        print(VERSION)
        return
    try:
        event = json.load(sys.stdin)
    except Exception:
        bail()
    if not isinstance(event, dict):
        bail()
    kind = event.get("hook_event_name") or ("PreToolUse" if "tool_name" in event else "")

    # Не читаем конфиг для дочерних сессий и несодержательных событий.
    if not public_item(event) or secondary(event) or event.get("stop_hook_active") or event.get("stopHookActive"):
        bail()
    questions = []
    result_type = "decision"
    if kind == "PreToolUse":
        if event.get("tool_name") != "AskUserQuestion":
            bail()
        questions = event.get("tool_input", {}).get("questions") or []
        text = question_body(questions)
    elif kind == "Notification":
        if event.get("notification_type") not in ACTIONABLE_NOTIFICATIONS:
            bail()
        text = field(event, "message")
    elif kind == "Stop":
        if telegram_turn(event, grace=True):
            bail()                    # ответ отправит мод
        text = field(event, "last_assistant_message")
        result_type = "completed"
    else:
        bail()

    direct = text if kind == "Stop" else ""
    final, transcript_id, from_background = transcript_turn(event, direct)
    if from_background:
        bail()
    if kind != "PreToolUse":
        text = AUTOMATIC_INPUT.sub("", text or final).strip()
    if not text:
        bail()
    identity = (field(event, "prompt_id", "promptId", "turn_id", "turnId")
                or field(event, "message_id", "messageId", "uuid") or transcript_id)

    try:
        cfg = common.read_config()
    except common.ConfigError:
        bail()
    token = cfg["bot_token"].strip()
    chat_id = str(cfg["chat_id"]).strip()

    # зеркалам сессии с модом при включённых уведомлениях неважно, где пользователь
    info = registration(event)
    if kind == "PreToolUse" or not info or not notify_on():
        mode = FORCED if telegram_turn(event) else away_state(cfg)
        if not mode:
            bail()                      # за компьютером — всё в терминале

    project = os.path.basename(str(event.get("cwd") or "").rstrip("/"))
    name = safe_title(one_line(info, "project") or project)
    title = safe_title(info.get("title"))
    header = name
    if name == DEFAULT_TITLE or title.startswith(f"{name} · "):
        header = title
    elif title not in {DEFAULT_TITLE, name}:
        combined = safe_title(f"{name} · {title}")
        if combined != DEFAULT_TITLE:
            header = combined

    body = "" if kind == "PreToolUse" else format_notification(header, result_type, text, provider="Claude")
    claim = claim_event(event, kind, identity, text)
    if claim is None:
        bail()
    if kind == "PreToolUse":
        auto = mode == AUTO           # сам сказал «отошёл» — за простоем не следим
        bot = Bot(token, chat_id, AUTO_POLL_CHUNK if auto else POLL_CHUNK)
        answer_questions(bot, questions, header, cfg.get("wait_timeout_sec", 3600),
                         came_back if auto else never, claim)
        return

    mirror_detached(Bot(token, chat_id), body, event, project, claim)


try:
    main()
except SystemExit:
    raise
except Exception:
    bail()
