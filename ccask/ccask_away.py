#!/usr/bin/env python3
"""Режим «я отошёл»: вопросы и сообщения Claude уходят в Telegram.

Обычно включать ничего не надо: хук сам считает, что ты отошёл, если клавиатуру
и мышь не трогали auto_away_idle_min минут (config.json, по умолчанию 30).
Команды ниже — ручное управление поверх автоматики.

  ccask_away.py on [минуты]   отошёл прямо сейчас (по умолчанию на 240 минут)
  ccask_away.py off           снять ручной режим (авто продолжает работать)
  ccask_away.py status        показать, куда сейчас пойдут вопросы и почему
"""

import datetime
import re
import subprocess
import sys
import time

import ccask_common as common

CONFIG = common.config_path()
AWAY = common.bridge_home() / ".claude" / "hooks" / ".ccask-away"
IOREG = "/usr/sbin/ioreg"
AUTO_IDLE_MIN = 30       # минут простоя по умолчанию (auto_away_idle_min)


def active_until():
    """Epoch, до которого режим действует. None, если выключен или просрочен."""
    try:
        until = float(AWAY.read_text().strip())
    except Exception:
        return None
    return until if until > time.time() else None


def idle_seconds():
    """Сколько секунд не трогали клавиатуру и мышь (macOS). None — узнать не удалось.

    Копия функции из ccask.py: файлы должны работать по отдельности.
    """
    try:
        out = subprocess.run(
            [IOREG, "-c", "IOHIDSystem"],
            capture_output=True, text=True, timeout=3,
        ).stdout
        found = re.findall(r'"HIDIdleTime"\s*=\s*(\d+)', out)
        return min(int(ns) for ns in found) / 1e9
    except Exception:
        return None


def auto_minutes():
    """(порог авто-режима в минутах или 0, есть ли рабочий конфиг)."""
    try:
        cfg = common.read_config()
        ready = ":" in cfg.get("bot_token", "") and bool(str(cfg.get("chat_id", "")).strip())
    except Exception:
        return AUTO_IDLE_MIN, False
    try:
        minutes = float(cfg.get("auto_away_idle_min", AUTO_IDLE_MIN))
    except Exception:
        minutes = AUTO_IDLE_MIN
    return (minutes if minutes > 0 else 0), ready


def hhmm(ts):
    return f"{datetime.datetime.fromtimestamp(ts):%H:%M}"


def mins(value):
    return f"{value:g}"


def status():
    until = active_until()
    threshold, ready = auto_minutes()
    idle = idle_seconds()
    idle_min = None if idle is None else int(idle // 60)

    if not ready:
        print("Сейчас: в терминале — хук не настроен")
    elif until:
        print(f"Сейчас: в Telegram — включено вручную до {hhmm(until)}")
    elif threshold and idle is not None and idle >= threshold * 60:
        print(f"Сейчас: в Telegram — авто: простой {idle_min} мин ≥ {mins(threshold)} мин")
    else:
        print("Сейчас: в терминале — за компьютером")

    if not threshold:
        print("Авто-режим: выключен (auto_away_idle_min = 0)")
    elif idle is None:
        print(f"Авто-режим: не работает — не удалось узнать время простоя ({IOREG})")
    else:
        print(f"Авто-режим: после {mins(threshold)} мин простоя; сейчас простой {idle_min} мин")
    print(f"Ручной режим: до {hhmm(until)}" if until else "Ручной режим: выключен")
    if not ready:
        print(f"⚠️ Конфиг {CONFIG} не найден или не заполнен — хук ничего не отправляет.")


def main():
    cmd = (sys.argv[1] if len(sys.argv) > 1 else "status").lower()

    if cmd == "on":
        minutes = int(sys.argv[2]) if len(sys.argv) > 2 else 240
        until = time.time() + minutes * 60
        AWAY.parent.mkdir(parents=True, exist_ok=True)
        AWAY.write_text(str(until))
        print(f"Отошёл до {hhmm(until)} — вопросы и сообщения идут в Telegram, вопросы ждут там до часа.")
    elif cmd == "off":
        AWAY.unlink(missing_ok=True)
        threshold, _ = auto_minutes()
        if threshold and idle_seconds() is not None:
            print(f"Ручной режим снят — вопросы в терминале. Авто-режим остаётся: "
                  f"после {mins(threshold)} мин простоя они снова пойдут в Telegram.")
        else:
            print("Вернулся — вопросы снова в терминале.")
    else:
        status()


main()
