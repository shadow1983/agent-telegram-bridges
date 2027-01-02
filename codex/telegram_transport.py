import json
import os
from pathlib import Path
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

try:
    from telegram_files import receive_file
except ModuleNotFoundError as error:
    checkout = Path(__file__).resolve().parent.parent
    if (error.name != "telegram_files" or not (checkout / "install.py").is_file()
            or not (checkout / "telegram_files.py").is_file()):
        raise
    sys.path.insert(0, str(checkout))
    try:
        from telegram_files import receive_file
    finally:
        sys.path.pop(0)

if os.name == "nt":
    import winbridge

OWNER_ID = 0
BOT_USERNAME = ""
KEYCHAIN_SERVICE = "codex-telegram-bridge.bot-token"


class TelegramError(Exception):
    """A Telegram request failed without exposing credentials."""


class TelegramConflict(TelegramError):
    """This bot already has an active Telegram ingress."""


class Telegram:
    def __init__(self, token):
        self._token = token
        self._base = f"https://api.telegram.org/bot{token}/"

    def request(self, method, **params):
        try:
            with urllib.request.urlopen(
                self._base + method,
                data=urllib.parse.urlencode(params).encode(),
                timeout=40 if method == "getUpdates" else 8,
            ) as response:
                payload = json.load(response)
            if isinstance(payload, dict):
                if payload.get("ok"):
                    return payload["result"]
                if payload.get("error_code") == 409:
                    raise TelegramConflict(method)
        except urllib.error.HTTPError as error:
            code = error.code
            error.close()
            if code == 409:
                raise TelegramConflict(method) from None
        except (OSError, ValueError, KeyError):
            pass
        raise TelegramError(method) from None

    def redact(self, text):
        return text.replace(self._token, "[redacted]")

    def receive_file(self, message, directory):
        return receive_file(self._token, message, directory)


def require_configuration():
    if (type(OWNER_ID) is not int or not 0 < OWNER_ID < 2**52
            or not isinstance(BOT_USERNAME, str)
            or re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", BOT_USERNAME) is None):
        raise RuntimeError("Telegram bridge is unconfigured. Run the installer to pair a bot.")


def read_token():
    require_configuration()
    if os.name == "nt":
        try:
            return winbridge.read_token("codex")
        except OSError:
            raise RuntimeError("Bot token is unavailable. Run the installer to check Windows pairing.") from None
    try:
        result = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", BOT_USERNAME, "-w"],
            capture_output=True, text=True, timeout=15, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise RuntimeError("Bot token is unavailable in Keychain") from None
    token = result.stdout.strip()
    identifier, separator, secret = token.partition(":")
    if result.returncode or not (identifier.isascii() and identifier.isdecimal() and separator and secret
                                 and secret.isascii()
                                 and all(c.isalnum() or c in "-_" for c in secret)):
        raise RuntimeError("Bot token is unavailable in Keychain")
    return token
