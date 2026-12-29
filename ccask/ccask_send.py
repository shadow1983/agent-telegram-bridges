#!/usr/bin/env python3
"""Отправить пользователю в Telegram текст из stdin от имени проекта.

  echo "текст" | python3 ccask_send.py --project NAME

Каждое сообщение начинается с «[NAME] », чтобы было видно, кто говорит
(по умолчанию NAME — имя текущей папки). Длинный текст режется на сообщения
по 4096 символов. Обычный текст, без parse_mode — ничего не переформатируется.
Номера отправленных сообщений запоминаются: ответ на такое сообщение реплаем
уйдёт слушателю этого проекта (ccask_listen.py).

  python3 ccask_send.py --outbox FILE

Отправить готовый ответ сессии из файла outbox/ (его пишет мод ccask-bridge) и удалить
файл. Первая строка — «✅ название сессии · Готово». Перед отправкой файл переименовывается в
*.sending, так что мод и демон не отправят его дважды; число ушедших частей пишется в
него же. Временная ошибка — файл возвращается на место, его дошлёт демон (как и
*.sending, брошенный упавшим процессом); отказ насовсем — остаётся как *.failed.

Код 0 — всё ушло; иначе короткая причина в stderr и ненулевой код.
Работает независимо от режима «я отошёл». Токен не печатается.
"""

import argparse
import os
import pathlib
import sys

import ccask_common as common
from telegram_content import format_multipart_reply, safe_title

SENT, FAILED, RETRY = 0, 1, 3    # итог send_outbox, он же код выхода


def give_up(claimed, home, name, token, chat_id):
    """Отказ насовсем: оставить файл как *.failed и один раз сказать владельцу."""
    os.rename(claimed, home.with_name(home.name + ".failed"))
    try:
        common.call(token, "sendMessage", {
            "chat_id": chat_id, "text": f"⚠️ Ответ сессии «{safe_title(name)}» не удалось отправить."}, 20)
    except Exception:
        pass                                # Telegram не принимает и это
    return FAILED


def send_outbox(path, token, chat_id):
    """Отправить файл outbox/ (или брошенный *.sending). SENT; RETRY — временная ошибка,
    файл на месте; FAILED."""
    home = path.with_name(path.name.split(".json")[0] + ".json")
    # имя каждый раз новое: брошенный *.sending тоже достанется ровно одному
    claimed = home.with_name(f"{home.name}.{os.getpid()}.{os.urandom(3).hex()}.sending")
    try:
        os.utime(path)                      # возраст *.sending считается от захвата
        os.rename(path, claimed)            # забирает ровно один отправитель
    except FileNotFoundError:
        print(f"ccask_send: нет файла {path.name} (уже отправлен?)", file=sys.stderr)
        return FAILED
    msg = common.read_json(claimed, None)
    if not isinstance(msg, dict):
        msg = {}
    key, title = common.one_line(msg.get("key")), common.one_line(msg.get("title"))
    text = common.clean(msg["text"]) if isinstance(msg.get("text"), str) else ""
    # Уже начатый ответ старого формата продолжает делиться на те же части.
    sent = common.number(msg.get("sent"))
    version = 1 if sent and msg.get("v") != 2 else 2
    msg = {"v": version, "key": key, "title": title, "text": text, "silent": msg.get("silent") is True,
           "reply_to": common.number(msg.get("reply_to")), "sent": sent}
    if not text.strip():
        print(f"ccask_send: в {home.name} нет текста", file=sys.stderr)
        return give_up(claimed, home, title or key, token, chat_id)

    if version == 1:
        rendered = f"✅ {title or f'[{key}]'}\n\n{text}"
    else:
        # Прямые ответы из чата сохраняют нарезку, даже когда длиннее обычного уведомления.
        rendered = format_multipart_reply(title, text, provider="Claude")
    chunks = common.split_text(rendered)
    if version == 2 and len(chunks) > 1 and not sent:
        common.write_json(claimed, msg)
    for i, chunk in enumerate(chunks):
        if i < msg["sent"]:                 # ушло в прошлый раз
            continue
        payload = {"chat_id": chat_id, "text": chunk}
        if i == 0 and msg["reply_to"]:
            payload["reply_parameters"] = {"message_id": msg["reply_to"],
                                           "allow_sending_without_reply": True}
        if msg["silent"]:
            payload["disable_notification"] = True
        try:
            res = common.call(token, "sendMessage", payload, 20)
            if not res.get("ok"):
                raise RuntimeError("Telegram ответил ok=false")
        except Exception as e:
            print(f"ccask_send: {home.name} не отправился ({common.describe_error(e)}); "
                  f"ушло частей {i} из {len(chunks)}", file=sys.stderr)
            common.write_json(claimed, dict(msg, sent=i))
            if common.is_permanent(e):
                return give_up(claimed, home, title or key, token, chat_id)
            os.rename(claimed, home)
            return RETRY
        try:
            common.record_sent(res["result"]["message_id"], key, title)
        except Exception:
            pass                            # не страшно: на реплай сработают другие правила
        if i + 1 < len(chunks):
            common.write_json(claimed, dict(msg, sent=i + 1))   # на случай падения
    claimed.unlink(missing_ok=True)
    return SENT


def main(argv=None, stdin=None):
    parser = argparse.ArgumentParser(description="Отправить текст из stdin в Telegram.")
    parser.add_argument("--project", default="")
    parser.add_argument("--outbox", metavar="FILE", help="отправить ответ сессии из файла")
    parser.add_argument("--version", action="version", version=common.VERSION)
    args = parser.parse_args(argv)
    if args.outbox:
        try:
            token, chat_id = common.load_config()
        except common.ConfigError as e:
            print(f"ccask_send: {e}", file=sys.stderr)
            return 2
        return send_outbox(pathlib.Path(args.outbox), token, chat_id)
    project = common.project_name(args.project)

    text = (stdin or sys.stdin).read()
    if not text.strip():
        print("ccask_send: пустой текст — нечего отправлять", file=sys.stderr)
        return 1
    try:
        token, chat_id = common.load_config()
    except common.ConfigError as e:
        print(f"ccask_send: {e}", file=sys.stderr)
        return 2

    try:
        known, _ = common.known_projects()
    except Exception:
        known = []
    if project not in known:
        print(f"ccask_send: warning: проект {project} сейчас не слушает Telegram — "
              f"ответ реплаем дойдёт, только если его слушатель запустится в ближайшие "
              f"15 минут", file=sys.stderr)

    prefix = f"[{project}] "
    chunks = common.split_text(text, common.TG_LIMIT - common.utf16_len(prefix))
    for i, chunk in enumerate(chunks):
        try:
            res = common.call(token, "sendMessage",
                              {"chat_id": chat_id, "text": prefix + chunk}, 20)
            if not res.get("ok"):
                raise RuntimeError("Telegram ответил ok=false")
        except Exception as e:
            reason = str(e) if isinstance(e, RuntimeError) else common.describe_error(e)
            print(f"ccask_send: не отправилось ({reason}); ушло частей {i} из {len(chunks)}",
                  file=sys.stderr)
            return 1
        try:
            common.record_sent(res["result"]["message_id"], project)
        except Exception:
            pass                        # не страшно: на реплай сработают другие правила
    return 0


if __name__ == "__main__":
    sys.exit(main())
