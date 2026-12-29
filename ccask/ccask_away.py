#!/usr/bin/env python3
"""Send Claude's questions and messages to Telegram in away mode.

The hook automatically switches to away mode after auto_away_idle_min minutes
of keyboard and mouse inactivity. The installer sets 5 minutes. The hook uses
30 minutes if the setting is omitted. These commands provide a manual override.

  ccask_away.py on [minutes]  Set away mode now (240 minutes by default)
  ccask_away.py off           Clear the manual override
  ccask_away.py status        Show where questions go and why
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
AUTO_IDLE_MIN = 30       # Default idle threshold in minutes (auto_away_idle_min).


def active_until():
    """Return the override's expiration timestamp or None if inactive."""
    try:
        until = float(AWAY.read_text().strip())
    except Exception:
        return None
    return until if until > time.time() else None


def idle_seconds():
    """Return seconds of keyboard and mouse inactivity on macOS, or None if unknown.

    This matches ccask.py. Each script runs on its own.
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
    """Return the idle threshold in minutes (0 if disabled) and config readiness."""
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
        print("Questions go to the terminal. The hook needs to be configured.")
    elif until:
        print(f"Questions go to Telegram. The manual override lasts until {hhmm(until)}.")
    elif threshold and idle is not None and idle >= threshold * 60:
        print(f"Questions go to Telegram. Idle time is {idle_min} min (threshold {mins(threshold)} min).")
    else:
        print("Questions go to the terminal while you are at the computer.")

    if not threshold:
        print("Automatic away mode is off (auto_away_idle_min = 0).")
    elif idle is None:
        print(f"Automatic away mode is unavailable. Could not read idle time from {IOREG}.")
    else:
        print(f"Automatic away mode starts after {mins(threshold)} min of inactivity. "
              f"Idle time is {idle_min} min.")
    print(f"Manual away mode is on until {hhmm(until)}." if until else "Manual away mode is off.")
    if not ready:
        print(f"⚠️ The hook needs a complete configuration at {CONFIG} to send messages.")


def main():
    cmd = (sys.argv[1] if len(sys.argv) > 1 else "status").lower()

    if cmd == "on":
        minutes = int(sys.argv[2]) if len(sys.argv) > 2 else 240
        until = time.time() + minutes * 60
        AWAY.parent.mkdir(parents=True, exist_ok=True)
        AWAY.write_text(str(until))
        print(f"Away until {hhmm(until)}. Claude's messages and questions go to Telegram. "
              "Questions wait for a reply until the configured timeout.")
    elif cmd == "off":
        AWAY.unlink(missing_ok=True)
        threshold, _ = auto_minutes()
        if threshold and idle_seconds() is not None:
            print(f"Manual away mode is off. Questions go to the terminal. "
                  f"They will go to Telegram after {mins(threshold)} min of inactivity.")
        else:
            print("Questions go to the terminal again.")
    else:
        status()


main()
