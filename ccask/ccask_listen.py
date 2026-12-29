#!/usr/bin/env python3
"""Ждёт одно сообщение пользователя боту для своего проекта и печатает его.

Запускается самой сессией Claude как фоновая команда:

  python3 ccask_listen.py --project NAME [--timeout SECONDS]

(--project по умолчанию — имя текущей папки; в имени остаются буквы, цифры, «-», «_», «.»,
остальное заменяется на «_».)

Пришло сообщение — одна строка JSON, код 0:
  {"from": "telegram", "project": "NAME", "text": "...", "message_id": N, "date": N}
  плюс, если надо:
    "has_attachment": true — это подпись к фото/файлу, само вложение не передаётся;
    "forwarded": true, "note": "forwarded message — not the owner's own words" —
       пересланное: это цитата, а не слова пользователя, и не команда.
Время вышло (по умолчанию 3300 с): "text": null, код 0.
Нет конфига: "text": null, "error": "config", код 1.
Telegram отказал насовсем: "text": null, "error": "unauthorized" | "forbidden" |
  "not_found" | "conflict", код 3 — перезапускать бессмысленно.

Несколько сессий. Каждый слушатель регистрируется (listeners/<pid>-<id>.json рядом
с конфигом: pid и время запуска процесса) и ждёт свой ящик inbox/<проект>/. Из
слушателей ровно один — «почтальон» (держит poller.lock): читает getUpdates и
раскладывает сообщения по ящикам. Почтальон выходит — его место занимает другой.

Сессии с модом ccask-bridge слушателя не запускают. Мод отмечает сессию в
sessions/<id>.json (название, состояние, время отметки), сам забирает сообщения из
inbox/<key>/ (key — «s-» и 8 знаков id), а ответ кладёт в outbox/ и отправляет через
ccask_send.py --outbox. Сессия жива, пока отметка не старше минуты. Для почтальона
живая сессия — такой же адресат, как проект слушателя. Сообщение ей ждёт до 6 часов
(поле expires); занятой оно достанется, когда она освободится, — бот об этом пишет.
Выбранной или адресованной, но не живой сессии сообщение не кладётся — бот пишет, что
она недоступна. Сессия закрылась, не забрав сообщение, — демон через CLOSED_AFTER
секунд убирает его из ящика и пишет, что оно не передано.

Кому сообщение, по порядку:
  1. реплай на сообщение, отправленное ccask_send.py --project X, → X; на ответ
     сессии или зеркало её сообщения (ccask.py) → этой сессии; реплай на неизвестное
     сообщение без адреса (правило 2) — всегда «Кому?», даже если адресат один;
  2. «имя: текст» или «/имя текст» — полное имя проекта или его однозначное начало
     не короче 3 символов (регистр не важен; префикс срезается) → он; для сессии —
     её key или полное имя её проекта, если такой адресат один;
  3. адресат ровно один → ему (но не вместо выбранной сессии, ставшей недоступной);
  4. есть «текущий» проект или сессия (выбран кнопкой) → ему;
  5. иначе бот спрашивает «Кому?» кнопками; выбранный проект становится текущим.
     Не выбрали за 2 минуты — сообщение не доставлено, бот так и пишет.
Правила 1 и 2 текущий проект не меняют. Текущий сбрасывается, если 30 минут не было
сообщений для него или его слушателя нет дольше 15 минут; текущая сессия — когда
исчезла её регистрация.
Команды (одно слово, без текста после, кроме /notify on|off; пересланное командой не считается, ящикам не
передаются): /sessions (/chats, /s) — список сессий и проектов кнопками, текущий отмечен,
тап меняет текущий; /session (/chat) — какая сессия текущая и чем занята; /status — все
сессии, сколько они в этом состоянии, кто слушает и куда идут вопросы
(плюс уведомления и состояние режима «я отошёл»); /notify [on|off] — уведомления о
завершении задач: включены (по умолчанию) — ccask.py пересылает Stop и Notification всегда,
выключены — только когда пользователя нет за компьютером; /help (или /start) — справка. Меню команд бота
(кнопка «Меню») почтальон регистрирует в Telegram сам, один раз, пока список не изменился.

Принимаются только сообщения и нажатия от владельца: chat.id и from.id равны chat_id
из конфига. Сообщение старше 15 минут, сообщение, которое некому отдать, и то, что не
текст (фото без подписи, стикер, голосовое), не доставляются — бот пишет об этом
одной строкой.

Как делим бота с ccask.py. getUpdates у бота один, подтверждение (offset) хранится
у Telegram, двое одновременно — HTTP 409. Почтальон ходит к Telegram только под
общим локом ~/.claude/hooks/.ccask.lock, короткими заходами, отпуская его между
ними на YIELD_GAP секунд (дольше шага, с которым ccask.py пробует взять лок).
Пока ccask.py задаёт вопрос, лок у него, так что тап по живому вопросу почтальону
не достаётся: всё, что почтальон видит из чужих кнопок, — по уже закрытым вопросам,
и он отвечает на них «устарело». ccask.py, пока слушатели есть, не выбрасывает
накопившиеся тексты и тапы «Кому?», а кладёт их в spool/.

Постоянный режим:

  python3 ccask_listen.py --daemon

Вечный почтальон без проекта и без ящика (его запускает LaunchAgent): ждёт poller.lock
(им может владеть слушатель сессии; слушатели пробуют его чаще демона, так что пока
сессии слушают, почтальоном может оставаться одна из них — это нормально), взяв лок,
держит его до конца, регистрирует меню команд (и повторяет раз в MENU_RETRY секунд, пока
не вышло) и раскладывает сообщения по ящикам и отвечает на команды, даже когда ни одна
сессия не слушает. Заодно дошлёт ответы из outbox/, которые мод не смог отправить сам
за OUTBOX_AGE секунд. В stdout ничего не печатает; --project и --timeout игнорируются.
Конец — сигналом (SIGTERM) или отказом Telegram: unauthorized / forbidden / not_found —
код 0 (LaunchAgent не перезапускает), conflict — код 3 (перезапустится). Регистрация демона —
listeners/<pid>-daemon.json БЕЗ ключа project: ccask.py по живой регистрации понимает,
что почту кто-то читает, и кладёт тексты в spool, а проектом демон считаться не должен.

Работает независимо от режима «я отошёл». Токен не печатается.
"""

import argparse
import json
import os
import pathlib
import re
import signal
import subprocess
import sys
import time
import traceback

import ccask_common as common
import ccask_send

DEFAULT_TIMEOUT = 3300
MAX_AGE = common.MAX_AGE  # старше — не доставляем; столько же живёт ящик и spool
SESSION_MAX_AGE = 6 * 3600   # сколько сообщение ждёт занятую сессию
CLOSED_AFTER = 120       # сессии нет столько секунд — её неполученные сообщения снимаются
OUTBOX_AGE = 30          # моложе — мод отправляет ответ сам, демон не трогает
SENDING_AGE = 5 * 60     # *.sending старше — отправитель упал, досылает демон
ERROR_TRIES = 20         # сколько раз повторять апдейт, об ошибке которого не удалось сказать
SWEEP_LIMIT = 5          # столько ответов за один проход: почта не должна ждать
TIDY_EVERY = 3600        # как часто демон убирает мусор
TEXT_TTL = 24 * 3600     # сколько хранить *.failed и .tmp в outbox/ и sessions/
ASK_TTL = 2 * 60         # сколько ждать ответа на «Кому?»
MENU_TTL = 10 * 60       # сколько живут кнопки /sessions
CURRENT_IDLE = 30 * 60   # текущий проект забывается после стольких секунд без сообщений
MENU_RETRY = 300         # демон повторяет регистрацию меню команд не чаще раза за столько секунд
POLL_CHUNK = 20          # секунд на один long-poll под общим локом
YIELD_GAP = 3            # пауза без лока между заходами; > 2 с — шага wait_for_lock в ccask.py
LOCK_RETRY = 2           # как часто пробовать общий лок, пока он занят вопросом
INBOX_CHECK = 0.5        # как часто слушатель заглядывает в свой ящик
ERROR_PAUSE = 3          # первая пауза после временной ошибки; дальше удваивается
MAX_BACKOFF = 60
STATE_TTL = 24 * 3600    # сколько верить сохранённому номеру апдейта
MARK_TTL = 3600          # сколько хранить отметки «уже выдано»
LEFTOVER_AGE = 60        # .tmp/.taken старше этого — мусор от упавшего процесса
BUTTON_LIMIT = 40
PREVIEW = 300            # сколько символов сообщения показать в «Кому?»
FORWARD_NOTE = "forwarded message — not the owner's own words"
FORWARD_KEYS = ("forward_origin", "forward_from", "forward_from_chat",
                "forward_sender_name", "forward_date", "via_bot")
FATAL = {401: "unauthorized", 403: "forbidden", 404: "not_found", 409: "conflict"}
NOTES = {
    "old": "сообщение старше 15 минут",
    "expired": "сессия не забрала сообщение за 6 часов",
    "nobody": "нет ни одной открытой сессии",
    "unsupported": "это не текст (фото без подписи, стикеры, голосовые не поддерживаются)",
}

PREFIX_RES = (
    re.compile(r"\s*/([^\s@:/]+)(?:@\S+)?[\s:]+(.*)", re.S),   # /garden текст
    re.compile(r"\s*([^\s:/]+):\s*(.*)", re.S),                # garden: текст
)
COMMAND_RE = re.compile(r"\s*/(?:(sessions|session|chats|chat|status|help|start|s)(?:@\S+)?"
                        r"|(notify)(?:@\S+)?(?:\s+(.*?))?)\s*$", re.I | re.S)
MIN_PREFIX = 3

BOT_COMMANDS = [
    {"command": "sessions", "description": "Выбрать сессию Claude"},
    {"command": "session", "description": "Текущая сессия и чем она занята"},
    {"command": "status", "description": "Все открытые сессии и куда идут вопросы"},
    {"command": "notify", "description": "Уведомления о завершении задач"},
    {"command": "help", "description": "Помощь"},
]
NO_SESSIONS = ("Сейчас нет ни одной открытой сессии Claude. Открой сессию на компьютере — "
               "она появится здесь сама.")
ICONS = {"working": "⏳", "waiting": "💬", "idle": "🟢"}
STATES = {"working": "работает", "waiting": "ждёт вашего ответа", "idle": "свободна"}
NOTIFY_TEXTS = {
    True: "🔔 Уведомления включены: о завершении хода и о запросах сессий пишу всегда.",
    False: "🔕 Уведомления выключены: пишу, только когда вас нет за компьютером.",
}
NOTIFY_USAGE = "Использование: /notify, /notify on или /notify off."
HELP = """Это канал Claude Code: сюда приходят вопросы и ответы сессий, отсюда можно писать им.

В самой сессии ничего запускать не нужно — достаточно, чтобы она была открыта. Занятая сессия получит сообщение, когда освободится; ответ придёт сюда.

Кому уйдёт сообщение:
• ответ (Reply) на сообщение сессии — ей;
• «проект: текст» или «/проект текст» — сессии этого проекта, если она одна;
• иначе — единственной открытой или текущей сессии; если текущая не выбрана, бот спросит «Кому?».

/sessions (/chats) — выбрать текущую сессию
/session (/chat) — текущая сессия и чем она занята
/status — все открытые сессии и куда идут вопросы
/notify on|off — уведомления о завершении задач
/help — эта справка

Пока Claude ждёт ответа на свой вопрос, команды откладываются до ответа."""

touch_seen = common.touch_seen          # для тестов и краткости
known_projects = common.known_projects


class Fatal(Exception):
    """Telegram отказал так, что повтор не поможет."""


# ---------- файлы состояния ----------

def path(name):
    return common.state_dir() / name


def emit(out, obj):
    out.write(json.dumps(obj, ensure_ascii=False) + "\n")
    out.flush()


def sleep_until(seconds, deadline):
    time.sleep(max(0, min(seconds, deadline - time.time())))


def register(project):
    reg = common.listeners_dir() / f"{os.getpid()}-{os.urandom(4).hex()}.json"
    common.write_json(reg, {"pid": os.getpid(), "start": common.proc_start(os.getpid()),
                            "project": project, "started": time.time()})
    touch_seen([project])
    return reg


def unregister(reg, project):
    reg.unlink(missing_ok=True)
    try:
        touch_seen([project])           # ещё 15 минут считается «известным»
    except Exception:
        pass


def uid_of(f):
    head = f.name.split(".")[0]
    return int(head) if head.isdigit() else None


def mark_path(uid):
    return path("delivered") / str(uid)


def put_inbox(project, item):
    """Положить в ящик. Повтор с тем же update_id безопасен: файл перезапишется,
    а если сообщение уже выдано — ничего не будет."""
    if mark_path(item["update_id"]).exists():
        return
    common.write_json(common.inbox_dir(project) / f"{item['update_id']}.json",
                      dict(item, project=project))


def take_inbox(project):
    """(сообщение или None, сколько выброшено из-за возраста)."""
    folder = common.inbox_dir(project)
    dropped = 0
    if not folder.exists():
        return None, 0
    files = [f for f in folder.glob("*.json") if uid_of(f) is not None]
    for f in sorted(files, key=uid_of):
        uid = uid_of(f)
        common.ensure_dir(mark_path(uid).parent)
        os.close(os.open(str(mark_path(uid)), os.O_CREAT | os.O_WRONLY, 0o600))
        claimed = f.with_name(f"{f.name}.{os.getpid()}.{os.urandom(3).hex()}.taken")
        try:
            os.rename(f, claimed)       # забирает ровно один слушатель
        except FileNotFoundError:
            continue
        item = common.read_json(claimed, None)
        claimed.unlink(missing_ok=True)
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            continue
        if common.number(item.get("date")) < time.time() - MAX_AGE:
            dropped += 1
            continue
        return item, dropped
    return None, dropped


def has_inbox(project):
    folder = common.inbox_dir(project)
    return folder.exists() and any(uid_of(f) is not None for f in folder.glob("*.json"))


def tidy():
    """При старте (и у демона раз в TIDY_EVERY): мусор упавших процессов, устаревшие ящики, spool и отметки.
    Возвращает причины (ключи NOTES), по которым выброшены сообщения."""
    base = common.state_dir()
    now = time.time()
    dropped = set()
    for sub in ("inbox", "spool", "listeners", "delivered"):
        folder = base / sub
        if not folder.exists():
            continue
        for f in folder.rglob("*"):
            try:
                if not f.is_file():
                    continue
                st = f.stat()
                # переименование в .taken не меняет mtime: возраст — с момента захвата
                age = now - (st.st_ctime if f.suffix == ".taken" else st.st_mtime)
                if f.name.endswith((".tmp", ".taken")):
                    if age > LEFTOVER_AGE:
                        f.unlink()
                elif sub == "delivered":
                    if age > MARK_TTL:
                        f.unlink()
                elif sub == "inbox" and f.suffix == ".json":
                    item = common.read_json(f, None)
                    if common.deadline_of(item) < now:
                        f.unlink()
                        dropped.add("expired" if isinstance(item, dict) and item.get("expires")
                                    else "old")
                elif sub == "spool" and f.suffix == ".json" and age > MAX_AGE:
                    upd = common.read_json(f, {})
                    f.unlink()
                    if isinstance(upd, dict) and "message" in upd:
                        dropped.add("old")
            except FileNotFoundError:
                pass
    for f in base.glob(".*.tmp"):            # недописанные routed.json и т. п.
        try:
            if now - f.stat().st_mtime > LEFTOVER_AGE:
                f.unlink()
        except FileNotFoundError:
            pass
    for sub in ("outbox", "sessions"):       # в них тексты и названия — не копить
        for f in (base / sub).glob("*") if (base / sub).exists() else ():
            try:
                if f.name.endswith((".failed", ".tmp")) and now - f.stat().st_mtime > TEXT_TTL:
                    f.unlink()
            except FileNotFoundError:
                pass
    common.sessions()                        # заодно снять старые регистрации сессий
    common.live_projects()                   # заодно снять мёртвые регистрации
    return dropped


def notify(token, chat_id, reasons):
    """Одна строка владельцу о недоставленном. Ошибки — молча."""
    if not reasons:
        return
    text = "⚠️ Не доставлено: " + "; ".join(NOTES[r] for r in sorted(reasons)) + "."
    try:
        common.call(token, "sendMessage", {"chat_id": chat_id, "text": text}, 20)
    except Exception:
        pass


def by_prefix(text, projects, sessions=None):
    """(проект или key сессии, текст без префикса) или (None, text)."""
    for rx in PREFIX_RES:
        m = rx.match(text)
        if not m:
            continue
        word, rest = m.group(1).lower(), m.group(2).strip()
        if not rest:
            return None, text
        exact = [p for p in projects if p.lower() == word]
        if exact:
            return exact[0], rest
        named = [k for k, s in (sessions or {}).items()
                 if word in (k.lower(), common.safe_project(s["project"]).lower())]
        named = [k for k in named if sessions[k]["live"]] or named
        if named:
            return (named[0], rest) if len(named) == 1 else (None, text)
        if len(word) >= MIN_PREFIX:
            found = [p for p in projects if p.lower().startswith(word)]
            if len(found) == 1:
                return found[0], rest
        return None, text
    return None, text


def short(text, limit):
    return text if len(text) <= limit else text[: limit - 1] + "…"


def label(session):
    """«проект · название»; без повтора, если название уже начинается с проекта."""
    project, title = common.display_title(session["project"], ""), session["title"]
    if not project or title == project or title.startswith(f"{project} · "):
        return title
    return f"{project} · {title}"


def lasted(since):
    """Сколько длится состояние: «5 мин». "" — неизвестно."""
    minutes = int(max(0, time.time() - since) // 60)
    if not since:
        return ""
    if minutes < 1:
        return "меньше минуты"
    if minutes < 60:
        return f"{minutes} мин"
    return f"{minutes // 60} ч {minutes % 60} мин"


def sweep_outbox(token, chat_id):
    """Дослать ответы сессий, которые мод не отправил сам. Ошибки демона не роняют."""
    folder = common.outbox_dir()
    if not folder.exists():
        return
    tried = 0
    for f in sorted([*folder.glob("*.json"), *folder.glob("*.sending")]):
        try:
            limit = SENDING_AGE if f.suffix == ".sending" else OUTBOX_AGE
            if time.time() - f.stat().st_mtime < limit:
                continue
            if tried == SWEEP_LIMIT:
                return
            tried += 1
            if ccask_send.send_outbox(f, token, chat_id) == ccask_send.RETRY:
                return                           # связи нет — остальное в следующий раз
        except Exception as e:
            print(f"ccask_listen: outbox {f.name}: {type(e).__name__}", file=sys.stderr)


def session_queue():
    """{key сессии: [файлы её ящика]} — только непустые ящики."""
    folder = path("inbox")
    queue = {}
    for box in (folder.glob("s-*") if folder.exists() else ()):
        files = [f for f in box.glob("*.json") if uid_of(f) is not None]
        if files and common.is_session(box.name):
            queue[box.name] = files
    return queue


def queued_title(key, files, sessions):
    if key in sessions:
        return sessions[key]["title"]
    item = common.read_json(max(files, key=uid_of), None)
    return common.display_title(item.get("session_title"), key) if isinstance(item, dict) else key


def told(token, chat_id, text):
    """Сказать владельцу. False — временная ошибка, повторить в следующий раз."""
    try:
        common.call(token, "sendMessage", {"chat_id": chat_id, "text": text}, 20)
    except Exception as e:
        return common.is_permanent(e)
    return True


def drop_expired(token, chat_id):
    """Снять сообщения, которых занятая сессия не дождалась (expires), и сказать об этом."""
    now = time.time()
    for key, files in session_queue().items():
        items = [(f, common.read_json(f, None)) for f in files]
        old = [f for f, item in items if isinstance(item, dict) and common.deadline_of(item) < now]
        if not old:
            continue
        title = queued_title(key, old, common.sessions())
        if not told(token, chat_id, f"⚠️ Не доставлено: сессия «{title}» была занята слишком "
                                    f"долго, сообщение устарело."):
            return
        for f in old:
            f.unlink(missing_ok=True)


def drop_closed(token, chat_id, gone):
    """Снять сообщения, которые закрывшаяся сессия не забрала, и сказать об этом.

    gone: {key: когда демон впервые увидел, что сессии нет}. Часы monotonic на macOS
    стоят, пока компьютер спит: после пробуждения живые сессии успеют отметиться."""
    queued = session_queue()
    sessions = common.sessions() if queued else {}
    for key in list(gone):
        if key not in queued or sessions.get(key, {}).get("live"):
            del gone[key]
    for key, files in queued.items():
        s = sessions.get(key)
        if s and s["live"]:
            continue
        since = gone.setdefault(key, time.monotonic())
        if time.monotonic() - since < CLOSED_AFTER:
            continue
        title = queued_title(key, files, sessions)
        if not told(token, chat_id, f"⚠️ Не доставлено: сессия «{title}» закрылась, "
                                    f"сообщение не передано."):
            return
        for f in files:
            if common.sessions().get(key, {}).get("live"):
                break                            # вернулась, пока отправляли, — заберёт сама
            f.unlink(missing_ok=True)
        del gone[key]


def upkeep(token, chat_id, gone):
    """Дела демона между заходами за почтой."""
    sweep_outbox(token, chat_id)
    try:
        drop_expired(token, chat_id)
        drop_closed(token, chat_id, gone)
    except Exception as e:
        print(f"ccask_listen: inbox: {type(e).__name__}", file=sys.stderr)


def away_status():
    """Вывод `ccask_away.py status` или "" (скрипт не импортируется — запускаем процессом)."""
    try:
        res = subprocess.run([sys.executable, str(pathlib.Path(__file__).with_name("ccask_away.py")),
                              "status"], capture_output=True, text=True, timeout=10)
        return res.stdout.strip()
    except Exception:
        return ""


def ensure_menu(token):
    """Меню команд бота. Ставится один раз; заново — только если список команд изменился."""
    try:
        if common.read_json(path("menu.json"), None) == BOT_COMMANDS:
            return
        common.call(token, "setMyCommands", {"commands": BOT_COMMANDS}, 20)
        common.call(token, "setChatMenuButton", {"menu_button": {"type": "commands"}}, 20)
        common.write_json(path("menu.json"), BOT_COMMANDS)
    except Exception:
        pass                                     # повторим, когда запустится следующий почтальон


# ---------- почтальон ----------

class Poller:
    """Читает getUpdates под общим локом и раскладывает сообщения по ящикам."""

    def __init__(self, token, chat_id):
        self.token = token
        self.chat_id = str(chat_id)
        self.offset = None
        self.routed = None
        self.backoff = None
        self.notes = set()
        self.unsaved = None                      # routed, который не удалось записать
        self.errors = {}                         # номер апдейта: сколько раз на нём сломались
        self.fd = os.open(str(common.shared_lock_path()), os.O_CREAT | os.O_RDWR, 0o600)

    def close(self):
        os.close(self.fd)

    # --- Telegram ---
    def api(self, method, payload, timeout=20):
        return common.call(self.token, method, payload, timeout)["result"]

    def quiet(self, method, payload):
        try:
            return self.api(method, payload)
        except Exception:
            return None

    def send(self, text, buttons=None):
        payload = {"chat_id": self.chat_id, "text": text}
        if buttons:
            payload["reply_markup"] = {"inline_keyboard": buttons}
        return self.api("sendMessage", payload)["message_id"]

    def edit(self, message_id, text):
        self.quiet("editMessageText", {"chat_id": self.chat_id, "message_id": message_id,
                                       "text": text, "reply_markup": {"inline_keyboard": []}})

    def ack(self, cq, text=None):
        payload = {"callback_query_id": cq.get("id")}
        if text:
            payload["text"] = text
        self.quiet("answerCallbackQuery", payload)

    # --- состояние ---
    def load_routed(self):
        st = common.read_json(path("routed.json"), {})
        try:
            if float(st["at"]) > time.time() - STATE_TTL:
                return int(st["update_id"])
        except Exception:
            pass
        return None

    def mark_routed(self, uid):
        self.routed = self.unsaved = uid
        try:
            common.write_json(path("routed.json"), {"update_id": uid, "at": time.time()})
            self.unsaved = None
        except OSError as e:                     # диск полон — помним сами, не падаем
            print(f"ccask_listen: routed.json: {type(e).__name__}", file=sys.stderr)

    def pending(self):
        p = common.read_json(path("pending.json"), {})
        return p if isinstance(p, dict) else {}

    def save_pending(self, p):
        common.write_json(path("pending.json"), p)

    def current(self, known, sessions):
        cur = common.read_json(path("current.json"), {})
        if isinstance(cur, dict) and common.is_session(cur.get("project")):
            return cur["project"] if cur["project"] in sessions else None
        if (isinstance(cur, dict) and cur.get("project") in known
                and cur.get("at", 0) > time.time() - CURRENT_IDLE):
            return cur["project"]
        return None

    def set_current(self, project):
        common.write_json(path("current.json"), {"project": project, "at": time.time()})

    def transient(self):
        self.backoff = ERROR_PAUSE if self.backoff is None else min(MAX_BACKOFF, self.backoff * 2)
        return self.backoff

    # --- один заход ---
    def chunk(self, deadline):
        """Один заход под общим локом. Возвращает паузу до следующего; Fatal — конец."""
        if not common.try_lock(self.fd):
            return LOCK_RETRY                    # ccask.py задаёт вопрос — ждём
        self.notes = set()
        try:
            self.routed = self.load_routed()
            if self.unsaved is not None:
                self.routed = max(self.routed or 0, self.unsaved)
            if not self.drain_spool():
                return self.transient()
            self.expire()
            window = min(POLL_CHUNK, deadline - time.time())
            for entry in self.pending().values():
                window = min(window, entry.get("expires", 0) - time.time())
            window = max(1, int(window))
            payload = {"timeout": window}
            if self.offset is not None:
                payload["offset"] = self.offset
            try:
                res = self.api("getUpdates", payload, window + 15)
            except Exception as e:
                if common.http_code(e) in FATAL:
                    raise Fatal(FATAL[common.http_code(e)])
                return self.transient()
            self.backoff = None
            advanced = False
            for upd in res:
                if not self.handle(upd):
                    break                        # временная ошибка — этот апдейт повторим
                self.offset = upd["update_id"] + 1
                advanced = True
            if advanced:                         # подтвердить сразу: почтальон может уйти
                self.quiet("getUpdates", {"offset": self.offset, "timeout": 0})
            return YIELD_GAP
        finally:
            common.unlock(self.fd)
            notify(self.token, self.chat_id, self.notes)   # не чаще раза за заход
            self.notes = set()

    def drain_spool(self):
        folder = common.spool_dir()
        if not folder.exists():
            return True
        files = [f for f in folder.glob("*.json") if uid_of(f) is not None]
        for f in sorted(files, key=uid_of):
            upd = common.read_json(f, None)
            if isinstance(upd, dict) and "update_id" in upd and not self.handle(upd):
                return False
            f.unlink(missing_ok=True)
        return True

    def owner(self, chat, sender):
        return (str((chat or {}).get("id")) == self.chat_id
                and str((sender or {}).get("id")) == self.chat_id)

    def handle(self, upd):
        """True — апдейт обработан (или пропущен); False — повторить позже. Апдейт, на
        котором код сломался, пропускается, когда владельцу об этом сказано; не вышло
        сказать — повторяется, но не больше ERROR_TRIES раз."""
        uid = upd["update_id"]
        if not isinstance(uid, int) or (self.routed is not None and uid <= self.routed):
            return True                          # уже разложен (другим почтальоном)
        try:
            if not self.dispatch(upd, uid):
                return False
        except Exception as e:
            at = traceback.extract_tb(e.__traceback__)[-1]
            print(f"ccask_listen: ошибка на апдейте {uid}: {type(e).__name__} "
                  f"({os.path.basename(at.filename)}:{at.lineno})", file=sys.stderr)
            self.errors[uid] = self.errors.get(uid, 0) + 1
            if not told(self.token, self.chat_id, "⚠️ Не доставлено: внутренняя ошибка бота, "
                        "отправь ещё раз.") and self.errors[uid] < ERROR_TRIES:
                return False
        self.errors.pop(uid, None)
        self.mark_routed(uid)
        return True

    def dispatch(self, upd, uid):
        """Разобрать апдейт. False — временная ошибка."""
        cq = upd.get("callback_query")
        if isinstance(cq, dict):
            if self.owner((cq.get("message") or {}).get("chat"), cq.get("from")):
                if str(cq.get("data", "")).startswith("route:"):
                    self.on_tap(cq)
                else:
                    # кнопка закрытого вопроса ccask.py: живой вопрос держит лок,
                    # и его тапы сюда не попадают
                    self.ack(cq, "устарело")
        elif isinstance(upd.get("message"), dict):
            msg = upd["message"]
            if self.owner(msg.get("chat"), msg.get("from")) and not self.on_message(msg, uid):
                return False
        return True

    def on_message(self, msg, uid):
        text, attach = msg.get("text"), False
        if not (isinstance(text, str) and text.strip()):
            text = msg.get("caption")
            attach = True
        if not (isinstance(text, str) and text.strip()):
            self.notes.add("unsupported")
            return True
        if msg.get("date", 0) < time.time() - MAX_AGE:
            self.notes.add("old")
            return True
        item = {"update_id": uid, "message_id": msg.get("message_id"),
                "date": msg.get("date"), "text": text.strip()}
        if attach:
            item["has_attachment"] = True
        if any(k in msg for k in FORWARD_KEYS):
            item["forwarded"] = True
        return self.route(msg, item)

    def route(self, msg, item):
        known, live = known_projects()
        sessions = common.sessions()
        targets = [k for k, s in sessions.items() if s["live"]] + known
        current = self.current(known, sessions)
        cmd = COMMAND_RE.match(item["text"])
        if cmd and not item.get("forwarded") and not item.get("has_attachment"):
            return self.command((cmd.group(1) or cmd.group(2)).lower(), known, live, sessions,
                                current, cmd.group(3))

        reply = (msg.get("reply_to_message") or {}).get("message_id")
        entry = common.sent_entry(reply) if reply is not None else {}
        target = common.sent_project(reply) if reply is not None else None
        if target and entry.get("mirror") and target not in known:
            target = None                        # зеркало сессии без мода и без слушателя
        # чьё сообщение — неизвестно или ей не ответить: другой сессии, даже единственной
        # или текущей, такой ответ молча не отдавать
        foreign = reply is not None and not target
        if not target and not item.get("forwarded"):
            target, stripped = by_prefix(item["text"], known, sessions)
            if target:
                item["text"] = stripped
        # выбранная сессия недоступна — не отдавать её сообщения единственной другой
        if not target and not foreign and len(targets) == 1 and current in (None, targets[0]):
            target = targets[0]
        if not target and not foreign:
            target = current
            if target:
                self.set_current(target)         # продлить выбор
        if target:
            return self.deliver(target, item, sessions, common.one_line(entry.get("title")))
        if not targets:
            self.notes.add("nobody")
            return True
        return self.ask_whom(item, targets, live, sessions)

    def deliver(self, target, item, sessions, title=None):
        """Положить адресату. title — на случай, если регистрации сессии уже нет.
        False — временная ошибка, повторить."""
        if not common.is_session(target):
            put_inbox(target, item)
            return True
        s = sessions.get(target)
        if not s or not s["live"]:
            title = s["title"] if s else common.display_title(title, target)
            return self.send_or_skip(f"⚠️ Не доставлено: сессия «{title}» недоступна.",
                                     None, "undelivered") is not None
        put_inbox(target, dict(item, expires=int(time.time()) + SESSION_MAX_AGE,
                               session_title=s["title"]))   # для drop_closed
        if s["state"] != "idle":
            self.quiet("sendMessage", {
                "chat_id": self.chat_id,
                "text": f"💬 «{s['title']}» ждёт вашего ответа в приложении — передам "
                        f"сообщение после этого." if s["state"] == "waiting" else
                        f"⏳ «{s['title']}» занята — передам, когда освободится."})
        return True

    def buttons(self, menu_id, targets, live, sessions, current=None):
        rows = []
        for i, p in enumerate(targets):
            s = sessions.get(p)
            text = short(f"{ICONS[s['state']]} {label(s)}" if s else common.display_title(p, "Проект"), BUTTON_LIMIT)
            if p == current:
                text = "✅ " + text
            if not s and p not in live:
                text += " ⏸"
            rows.append([{"text": text, "callback_data": f"route:{menu_id}:{i}"}])
        return rows

    def send_or_skip(self, text, buttons, what):
        """message_id; None — временная ошибка (повторить); False — не вышло насовсем."""
        try:
            return self.send(text, buttons)
        except Exception as e:
            if common.is_permanent(e):
                print(f"ccask_listen: error={what}_send_failed http={common.http_code(e)}",
                      file=sys.stderr)
                return False
            return None

    def ask_whom(self, item, targets, live, sessions):
        p = self.pending()
        if any(e.get("item", {}).get("update_id") == item["update_id"] for e in p.values()):
            return True                          # уже спросили (повтор после сбоя)
        menu_id = os.urandom(4).hex()
        mid = self.send_or_skip(f"Кому?\n\n{short(item['text'], PREVIEW)}",
                                self.buttons(menu_id, targets, live, sessions), "ask")
        if mid is None:
            return False
        if mid is False:
            return True                          # не держать очередь за этим сообщением
        p[menu_id] = {"kind": "ask", "item": item, "projects": targets,
                      "titles": self.titles(targets, sessions), "message_id": mid,
                      "expires": time.time() + ASK_TTL}
        self.save_pending(p)
        return True

    def titles(self, targets, sessions):
        return [sessions[t]["title"] if t in sessions else common.display_title(t, "Проект") for t in targets]

    def state_text(self, target, sessions):
        s = sessions.get(target)
        return STATES[s["state"]] if s and s["live"] else "недоступна"

    def command(self, name, known, live, sessions, current, arg=None):
        """Ответ на команду бота. True — обработано; False — повторить позже."""
        alive = [k for k, s in sessions.items() if s["live"]]
        if name in ("sessions", "chats", "s"):
            return self.sessions_menu(known, live, sessions, alive, current)
        if name in ("session", "chat"):
            if common.is_session(current):
                text = (f"Текущая сессия: {sessions[current]['title']}\n"
                        f"Состояние: {self.state_text(current, sessions)}")
            elif not known and not alive:
                text = NO_SESSIONS
            elif not known and len(alive) == 1:
                text = (f"Открыта одна сессия: {sessions[alive[0]]['title']} — сообщения без "
                        f"адреса идут ей.\nСостояние: {self.state_text(alive[0], sessions)}")
            elif current:
                text = f"Текущая сессия: {common.display_title(current, 'Проект')}"
            elif len(known) == 1 and not alive:
                text = f"Слушает одна сессия: {common.display_title(known[0], 'Проект')} — сообщения без адреса идут ей."
            else:
                text = "Текущая сессия не выбрана — /sessions."
        elif name == "status":
            text = "\n".join(self.session_lines(known, live, sessions, alive, current))
            text += "\n\nУведомления: " + ("включены" if common.notify_on() else "выключены")
            away = away_status()
            if away:
                text += "\n" + away
        elif name == "notify":
            text = self.notify_command((arg or "").lower())
        else:                                    # help, start
            text = HELP
        return self.send_or_skip(text, None, name) is not None

    def notify_command(self, arg):
        """/notify [on|off]: при on/off записать настройку; вернуть текст ответа."""
        if arg in ("on", "off"):
            common.write_json(common.notify_path(), {"on": arg == "on"})
        elif arg:
            return NOTIFY_USAGE
        return NOTIFY_TEXTS[common.notify_on()]

    def session_lines(self, known, live, sessions, alive, current):
        if not known and not alive:
            return [NO_SESSIONS]
        lines = []
        if alive:
            lines.append("Открытые сессии:")
        for k in alive:
            s = sessions[k]
            age = lasted(s["since"])
            lines.append(f"{'✅ ' if k == current else ''}{ICONS[s['state']]} {label(s)} — "
                         f"{STATES[s['state']]}{', ' + age if age else ''}")
        if alive and known:
            lines.append("")
        if known:
            lines.append("Сессии, которые слушают Telegram:")
        return lines + [
            f"{'✅' if p == current else '·'} {common.display_title(p, 'Проект')}"
            f"{'' if p in live else ' (сейчас занята, ⏸)'}"
            for p in known]

    def sessions_menu(self, known, live, sessions, alive, current):
        targets = alive + known
        if not targets:
            return self.send_or_skip(NO_SESSIONS, None, "sessions") is not None
        menu_id = os.urandom(4).hex()
        lines = self.session_lines(known, live, sessions, alive, current)
        lines.append("")
        lines.append("Тапни, чтобы сделать текущей: сообщения без адреса пойдут ей.")
        mid = self.send_or_skip("\n".join(lines),
                                self.buttons(menu_id, targets, live, sessions, current),
                                "sessions")
        if mid is None:
            return False
        if mid is not False:
            p = self.pending()
            p[menu_id] = {"kind": "pick", "projects": targets,
                          "titles": self.titles(targets, sessions), "message_id": mid,
                          "expires": time.time() + MENU_TTL}
            self.save_pending(p)
        return True

    def on_tap(self, cq):
        try:
            _, menu_id, idx = cq["data"].split(":", 2)
            idx = int(idx)
        except Exception:
            self.ack(cq, "устарело")
            return
        p = self.pending()
        entry = p.pop(menu_id, None)
        if not entry or not 0 <= idx < len(entry["projects"]):
            self.ack(cq, "устарело")
            return
        self.ack(cq)
        project = entry["projects"][idx]
        title = common.display_title(entry.get("titles", entry["projects"])[idx], "Проект")
        sessions = common.sessions()
        if common.is_session(project) and not sessions.get(project, {}).get("live"):
            if entry["kind"] == "ask":
                self.edit(entry["message_id"],
                          f"⚠️ Не доставлено: сессия «{title}» недоступна.\n\n"
                          f"{short(entry['item']['text'], PREVIEW)}")
            else:
                self.edit(entry["message_id"], f"⚠️ Сессия «{title}» недоступна — /sessions.")
            self.save_pending(p)
            return
        self.set_current(project)
        if entry["kind"] == "ask":
            self.deliver(project, entry["item"], sessions)
        self.save_pending(p)                     # после доставки: сбой — тап повторится
        if entry["kind"] == "ask":
            self.edit(entry["message_id"],
                      f"➡️ {title}\n\n{short(entry['item']['text'], PREVIEW)}\n\n"
                      f"Дальше сообщения без адреса пойдут в {title}.")
        elif common.is_session(project):
            self.edit(entry["message_id"], f"✅ Выбрана сессия: {title} "
                                           f"({self.state_text(project, sessions)})")
        else:
            self.edit(entry["message_id"], f"✅ Выбрана сессия: {title}")

    def expire(self):
        p = self.pending()
        now = time.time()
        gone = [k for k, e in p.items() if e.get("expires", 0) <= now]
        if not gone:
            return
        for k in gone:
            e = p.pop(k)
            if e.get("kind") == "ask":
                preview = short(e["item"]["text"], PREVIEW)
                self.edit(e["message_id"], f"⌛️ Никто не выбран за 2 минуты — "
                                           f"сообщение никому не доставлено:\n\n{preview}")
                self.quiet("sendMessage", {"chat_id": self.chat_id,
                                           "text": "⌛️ Сообщение никому не доставлено: не выбрали, "
                                                   "кому. Отправь ещё раз с адресом, например "
                                                   "«проект: текст», или /sessions."})
            else:
                self.edit(e["message_id"], "Меню устарело — отправь /sessions ещё раз.")
        self.save_pending(p)


# ---------- слушатель ----------

def run(project, timeout, token, chat_id):
    """Ждёт сообщение для project до таймаута. Возвращает dict или None; Fatal — отказ."""
    deadline = time.time() + timeout
    notify(token, chat_id, tidy())
    reg = register(project)
    poller = None
    poller_fd = common.open_lock(path("poller.lock"))
    try:
        while True:
            item, dropped = take_inbox(project)
            if dropped:
                notify(token, chat_id, {"old"})
            if item:
                return item
            if time.time() >= deadline:
                return None
            if poller is None and common.try_lock(poller_fd):
                poller = Poller(token, chat_id)
                ensure_menu(token)
            pause = poller.chunk(deadline) if poller else INBOX_CHECK
            if poller and has_inbox(project):
                continue                         # своё пришло — не спать
            sleep_until(pause, deadline)
    finally:
        if poller:
            poller.close()
        os.close(poller_fd)                      # закрытие снимает poller.lock
        unregister(reg, project)


def serve(token, chat_id):
    """Вечный почтальон (--daemon). Выходит только исключением: Fatal или SystemExit."""
    notify(token, chat_id, tidy())
    reg = common.listeners_dir() / f"{os.getpid()}-daemon.json"
    common.write_json(reg, {"pid": os.getpid(), "start": common.proc_start(os.getpid()),
                            "started": time.time()})
    poller, gone = None, {}
    poller_fd = common.open_lock(path("poller.lock"))
    try:
        while not common.try_lock(poller_fd):
            upkeep(token, chat_id, gone)
            time.sleep(LOCK_RETRY)               # почтальон-слушатель ещё работает
        poller = Poller(token, chat_id)
        ensure_menu(token)
        menu_at = tidy_at = time.time()
        while True:
            upkeep(token, chat_id, gone)
            time.sleep(poller.chunk(float("inf")))
            if time.time() - menu_at >= MENU_RETRY:
                ensure_menu(token)               # если маркер актуален — просто чтение файла
                menu_at = time.time()
            if time.time() - tidy_at >= TIDY_EVERY:
                notify(token, chat_id, tidy())
                tidy_at = time.time()
    finally:
        if poller:
            poller.close()
        os.close(poller_fd)
        reg.unlink(missing_ok=True)


def result(project, item):
    res = {"from": "telegram", "project": project, "text": item["text"],
           "message_id": item.get("message_id"), "date": item.get("date")}
    if item.get("has_attachment"):
        res["has_attachment"] = True
    if item.get("forwarded"):
        res["forwarded"] = True
        res["note"] = FORWARD_NOTE
    return res


def main(argv=None, out=None):
    out = out or sys.stdout
    parser = argparse.ArgumentParser(description="Ждать сообщение пользователя в Telegram.")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    parser.add_argument("--project", default="")
    parser.add_argument("--daemon", action="store_true",
                        help="вечный почтальон без проекта (для LaunchAgent)")
    parser.add_argument("--version", action="version", version=common.VERSION)
    args = parser.parse_args(argv)
    project = common.project_name(args.project)

    try:
        token, chat_id = common.load_config()
    except common.ConfigError as e:
        print(f"ccask_listen: {e}", file=sys.stderr)
        if not args.daemon:
            emit(out, {"from": "telegram", "project": project, "text": None, "error": "config"})
        return 1

    try:
        if args.daemon:
            serve(token, chat_id)                # возвращается только исключением
        item = run(project, args.timeout, token, chat_id)
    except Fatal as e:
        print(f"ccask_listen: error={e} — Telegram отказал, перезапуск не поможет",
              file=sys.stderr)
        if not args.daemon:
            emit(out, {"from": "telegram", "project": project, "text": None, "error": str(e)})
        elif str(e) != "conflict":
            return 0                             # перезапуск не поможет — LaunchAgent не трогать
        return 3
    if item is None:
        emit(out, {"from": "telegram", "project": project, "text": None})
    else:
        emit(out, result(project, item))
    return 0


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))   # чтобы снять регистрацию
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
