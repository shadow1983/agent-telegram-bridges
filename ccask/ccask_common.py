"""Общее для ccask_listen.py и ccask_send.py: конфиг, пути и права состояния, локи,
регистрации слушателей, вызов Telegram API, нарезка текста.

Хук и демон используют общий конфиг, лок ~/.claude/hooks/.ccask.lock и папки
состояния. Установленная копия привязана к домашней папке при установке.

Папки sessions/ и outbox/ пишет мод ccask-bridge, работающий внутри каждой сессии
Claude: в первой — кто открыт и чем занят, во второй — готовые ответы. Мод же
забирает сообщения из inbox/<key>/.

Токен живёт только в памяти: не печатается, не пишется в лог, не попадает в аргументы.
Все создаваемые папки — 0700, файлы — 0600; права самой ~/.config/ccask не меняются.
"""

import contextlib
import fcntl
import json
import os
import pathlib
import re
import stat
import subprocess
import time
import urllib.error
import urllib.request

from telegram_content import DEFAULT_TITLE, safe_title

INSTALL_HOME = None  # Bound by setup_claude.py in its installed copy.
VERSION = "ccask 3.1 (2026-12-26)"
API = "https://api.telegram.org/bot{token}/{method}"
TG_LIMIT = 4096          # максимум символов в сообщении Telegram (считает в UTF-16)
SENT_TTL = 3 * 24 * 3600 # сколько помнить, какой проект отправил сообщение
KNOWN_TTL = 15 * 60      # проект «известен» столько после ухода его слушателя
MAX_AGE = 15 * 60        # сообщение из Telegram старше не доставляем
NAME_BAD = re.compile(r"[^\w.-]")
SESSION_LIVE = 60        # сессия жива, если мод отмечался не раньше стольких секунд назад
SESSION_TTL = 24 * 3600  # регистрация старше — мусор
SESSION_KEY = re.compile(r"s-[0-9a-fA-F]{8}")
TITLE_LIMIT = 80         # название сессии в сообщениях бота


class ConfigError(Exception):
    """Конфига нет или он не заполнен. Текст ошибки — без содержимого конфига."""


# ---------- пути и права ----------

def bridge_home():
    return pathlib.Path(INSTALL_HOME) if INSTALL_HOME is not None else pathlib.Path.home()


def config_path():
    default = bridge_home() / ".config" / "ccask" / "config.json"
    return default if INSTALL_HOME is not None else pathlib.Path(os.environ.get("CCASK_CONFIG", default))


def state_dir():
    return config_path().parent


def shared_lock_path():
    """Тот же лок, что в ccask.py: getUpdates читает один процесс за раз."""
    return bridge_home() / ".claude" / "hooks" / ".ccask.lock"


def listeners_dir():
    return state_dir() / "listeners"     # то же имя, что LISTENERS в ccask.py


def spool_dir():
    return state_dir() / "spool"         # то же имя, что SPOOL в ccask.py


def seen_path():
    return state_dir() / "seen.json"     # то же имя, что SEEN в ccask.py


def sessions_dir():
    return state_dir() / "sessions"      # то же имя, что SESSIONS в ccask.py


def notify_path():
    return state_dir() / "notify.json"   # то же имя, что NOTIFY в ccask.py


def outbox_dir():
    return state_dir() / "outbox"


def safe_project(name):
    """Имя проекта, годное в имя папки: буквы, цифры, «-», «_», «.»; не «.»/«..», не пустое."""
    name = NAME_BAD.sub("_", (name or "").strip())
    if not name.strip("."):
        name = "_" * max(1, len(name))
    if name.startswith("."):
        name = "_" + name[1:]
    return name


def project_name(value):
    """Имя проекта для обоих инструментов: заданное или имя текущей папки."""
    return safe_project((value or "").strip() or os.path.basename(os.getcwd().rstrip("/")))


def inbox_dir(project):
    return state_dir() / "inbox" / safe_project(project)


def ensure_dir(path):
    """Создать папку и недостающие промежуточные под state_dir с правами 0700.

    Уже существующие папки (в том числе саму state_dir) не трогает.
    """
    path = pathlib.Path(path)
    base = state_dir()
    try:
        rel = path.relative_to(base)
    except ValueError:
        path.mkdir(parents=True, exist_ok=True)
        return
    if not base.exists():
        base.mkdir(parents=True, mode=0o700)
    cur = base
    for part in rel.parts:
        cur = cur / part
        try:
            cur.mkdir(mode=0o700)
            os.chmod(cur, 0o700)         # mkdir подчиняется umask — выставить явно
        except FileExistsError:
            pass


# ---------- конфиг и API ----------

def read_private_json(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise ConfigError("Unsafe permissions or ownership on the ccask configuration.")
        return json.load(stream)


def read_config():
    """Load the configuration, verifying the pinned installation's paired bot and owner."""
    path = config_path()
    try:
        cfg = read_private_json(path) if INSTALL_HOME is not None else json.loads(path.read_text())
    except (OSError, ValueError):
        raise ConfigError(f"не читается конфиг {path}") from None
    if not isinstance(cfg, dict):
        raise ConfigError(f"неожиданный формат конфига {path}")
    token, owner = cfg.get("bot_token"), cfg.get("chat_id")
    if not isinstance(token, str) or ":" not in token or owner is None or not str(owner).strip():
        raise ConfigError(f"в конфиге {path} не заполнены bot_token или chat_id")
    if INSTALL_HOME is not None:
        pairing = bridge_home() / ".config" / "agent-telegram-bridges" / "identities.json"
        try:
            records = read_private_json(pairing)
        except (OSError, ValueError):
            raise ConfigError("Cannot read the local Telegram bridge identities.") from None
        identity = records.get("claude") if isinstance(records, dict) else None
        if (not isinstance(identity, dict) or identity.get("stage") not in ("paired", "managed")
                or type(identity.get("bot_id")) is not int or identity["bot_id"] <= 0
                or type(owner) is not int or owner <= 0 or type(identity.get("owner_id")) is not int
                or owner != identity["owner_id"]
                or not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token)
                or token.partition(":")[0] != str(identity["bot_id"])):
            raise ConfigError("The configured Telegram bot or owner differs from the paired Claude identity.")
    return cfg


def load_config():
    """(token, chat_id) из конфига или ConfigError."""
    cfg = read_config()
    return cfg["bot_token"].strip(), str(cfg["chat_id"]).strip()


def call(token, method, payload, timeout):
    req = urllib.request.Request(
        API.format(token=token, method=method),
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def http_code(exc):
    return exc.code if isinstance(exc, urllib.error.HTTPError) else None


def is_permanent(exc):
    """Ошибка, которую повтор не исправит: 4xx, кроме 429 (подождать)."""
    code = http_code(exc)
    return code is not None and 400 <= code < 500 and code != 429


def describe_error(exc):
    """Короткое описание ошибки сети без URL (в URL — токен)."""
    code = http_code(exc)
    return f"HTTP {code}" if code is not None else type(exc).__name__


# ---------- файлы ----------

def try_lock(fd):
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def unlock(fd):
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


def open_lock(path):
    ensure_dir(path.parent)
    return os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)


@contextlib.contextmanager
def file_lock(path):
    """Короткий блокирующий лок для read-modify-write маленьких файлов."""
    fd = open_lock(path)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def write_json(path, obj):
    """Атомарная запись (права 600): читатель видит либо старый файл, либо новый."""
    ensure_dir(path.parent)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{os.urandom(3).hex()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


def read_json(path, default):
    try:
        return json.loads(path.read_text())
    except Exception:
        return default


def notify_on():
    """Уведомления включены? Как в ccask.py: нет файла или он испорчен — да."""
    try:
        return json.loads(notify_path().read_text())["on"] is not False
    except Exception:
        return True


# ---------- регистрации слушателей ----------

def proc_start(pid):
    """Метка времени запуска процесса (чтобы чужой процесс с тем же pid не считался).
    None — узнать не удалось."""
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
    """Регистрация живая: pid жив и это тот же процесс (совпало время запуска).
    Если время сейчас узнать не удалось — верим pid'у, чтобы не снять живого."""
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


def touch_seen(projects):
    if not projects:
        return
    now = time.time()
    with file_lock(state_dir() / "seen.lock"):
        seen = read_json(seen_path(), {})
        if not isinstance(seen, dict):
            seen = {}
        seen = {p: t for p, t in seen.items()
                if isinstance(t, (int, float)) and t > now - KNOWN_TTL}
        for p in projects:
            seen[p] = now
        write_json(seen_path(), seen)


def forget_seen(projects):
    if not projects:
        return
    with file_lock(state_dir() / "seen.lock"):
        seen = read_json(seen_path(), {})
        if isinstance(seen, dict):
            write_json(seen_path(), {p: t for p, t in seen.items() if p not in projects})


def live_projects():
    """Проекты работающих слушателей. Мёртвые регистрации (процесс умер или pid занят
    другим процессом) удаляются, и такой проект сразу перестаёт быть «известным»."""
    live, dead = set(), set()
    folder = listeners_dir()
    if not folder.exists():
        return live
    for reg in folder.glob("*.json"):
        info = read_json(reg, None)
        if registration_live(info):
            if info.get("project"):         # у демона (--daemon) проекта нет
                live.add(info["project"])
            continue
        reg.unlink(missing_ok=True)
        if isinstance(info, dict) and info.get("project"):
            dead.add(info["project"])
    touch_seen(sorted(live))
    forget_seen(dead - live)
    return live


def known_projects():
    """(все известные проекты по порядку, работающие сейчас). «Известный» — слушает
    сейчас или слушал в последние KNOWN_TTL секунд."""
    live = live_projects()
    seen = read_json(seen_path(), {})
    now = time.time()
    known = set(live)
    if isinstance(seen, dict):
        known |= {p for p, t in seen.items()
                  if isinstance(t, (int, float)) and t > now - KNOWN_TTL}
    return sorted(known, key=str.lower), live


# ---------- сессии с модом ccask-bridge ----------

def number(value):
    """Число из чужого файла; всё остальное (нет поля, строка, NaN) — 0."""
    ok = isinstance(value, (int, float)) and not isinstance(value, bool) and abs(value) < 1e12
    return value if ok else 0


def clean(text):
    """Без половинок эмодзи (JS режет строки посередине): их нельзя ни записать, ни отправить."""
    return text.encode("utf-8", "ignore").decode()


def one_line(value):
    return " ".join(clean(value).split()) if isinstance(value, str) else ""


def deadline_of(item):
    """До какого времени сообщение из ящика годится: expires или 15 минут от date."""
    if not isinstance(item, dict):
        return 0
    return number(item.get("expires")) or number(item.get("date")) + MAX_AGE


def is_session(target):
    """Адресат — сессия с модом (её key), а не проект слушателя."""
    return isinstance(target, str) and SESSION_KEY.fullmatch(target) is not None


def display_title(value, fallback):
    title = safe_title(value, max_length=len(value) if isinstance(value, str) else TITLE_LIMIT)
    if title == DEFAULT_TITLE:
        return fallback
    return title if len(title) <= TITLE_LIMIT else title[:TITLE_LIMIT - 1] + "…"


def sessions():
    """Зарегистрированные сессии по названию: {key: {title, project, state, since, beat,
    live}}. Файлу не верим: поля могут отсутствовать или быть не того типа."""
    found = {}
    folder = sessions_dir()
    if not folder.exists():
        return found
    now = time.time()
    for f in folder.glob("*.json"):
        info = read_json(f, None)
        if not isinstance(info, dict):
            info = {}
        beat = number(info.get("heartbeat"))
        live = abs(now - beat) <= SESSION_LIVE   # отметка из будущего — тоже не жива
        try:
            last = beat if 0 < beat <= now + SESSION_LIVE else f.stat().st_mtime
            if last < now - SESSION_TTL:
                f.unlink()
                continue
        except FileNotFoundError:
            continue
        key = info.get("key")
        if not is_session(key):
            key = "s-" + f.stem[:8]
        if not is_session(key) or (
                key in found and (found[key]["live"], found[key]["beat"]) >= (live, beat)):
            continue
        cwd = info.get("cwd")
        project = one_line(info.get("project")) or (
            one_line(os.path.basename(cwd.rstrip("/"))) if isinstance(cwd, str) else "")
        display_project = display_title(project, "")
        title = display_title(info.get("title"), f"{display_project} · {key}" if display_project else key)
        state = info.get("state")
        found[key] = {"title": title, "project": project, "beat": beat,
                      "state": state if state in ("working", "waiting") else "idle",
                      "since": number(info.get("state_since")),
                      "live": live}
    return dict(sorted(found.items(), key=lambda kv: (kv[1]["title"].lower(), kv[0])))


# ---------- кто что отправил ----------

def sent_map_path():
    return state_dir() / "sent.json"


def record_sent(message_id, project, title=None):
    """Запомнить, что сообщение message_id отправил проект или сессия project (для
    ответов-реплаев). title — название сессии: пригодится, когда она уже закрыта."""
    if not isinstance(project, str) or safe_project(project) != project:
        return                              # чужой файл принёс не имя
    now = time.time()
    with file_lock(state_dir() / "sent.lock"):
        sent = read_json(sent_map_path(), {})
        if not isinstance(sent, dict):
            sent = {}
        sent = {k: v for k, v in sent.items()
                if isinstance(v, dict) and v.get("at", 0) > now - SENT_TTL}
        sent[str(message_id)] = {"project": project, "at": now}
        if title:
            sent[str(message_id)]["title"] = title
        write_json(sent_map_path(), sent)


def sent_entry(message_id):
    sent = read_json(sent_map_path(), {})
    entry = sent.get(str(message_id)) if isinstance(sent, dict) else None
    if isinstance(entry, dict) and entry.get("at", 0) > time.time() - SENT_TTL:
        return entry
    return {}


def sent_project(message_id):
    project = sent_entry(message_id).get("project")
    return project if isinstance(project, str) else None


# ---------- текст ----------

def utf16_len(text):
    return len(text.encode("utf-16-le", errors="surrogatepass")) // 2


def split_text(text, limit=TG_LIMIT):
    """Нарезать на куски не длиннее limit единиц UTF-16.

    Режет по последнему переводу строки во второй половине куска, иначе — ровно по
    лимиту. Склейка кусков даёт исходный текст; куски из одних пробелов выкидываются
    (Telegram их не принимает).
    """
    chunks = []
    while text:
        if utf16_len(text) <= limit:
            chunks.append(text)
            break
        units = cut = 0
        for ch in text:
            step = 2 if ord(ch) > 0xFFFF else 1
            if units + step > limit:
                break
            units += step
            cut += 1
        newline = text.rfind("\n", 0, cut)
        if newline >= cut // 2:
            cut = newline + 1
        chunks.append(text[:cut])
        text = text[cut:]
    return [c for c in chunks if c.strip()]
