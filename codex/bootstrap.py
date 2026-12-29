"""Validate and initialize the local Codex Telegram bridge."""

import argparse
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile
import time

if os.name == "nt":
    # The installer runs this preflight directly from the source directory.
    if not Path(__file__).with_name("winbridge.py").is_file():
        source_root = Path(__file__).absolute().parent.parent
        if (source_root / "install.py").is_file() and (source_root / "winbridge.py").is_file():
            sys.path.insert(1, str(source_root))
    import winbridge as fcntl
else:
    import fcntl

from native_alerts import (
    CODEX_STATE, eligible_threads, nonempty, private_config_path, publish_file,
    read_config, read_only, recent_events, save_config, sidebar_rows,
)
from native_dispatch import ACTIVATION_KEY
from native_queue import Queue, STATE
from native_send import NativeError, activate, activation_floor, locate_codex_cli
import telegram_transport

QUEUE_COLUMNS = {
    "registry": "route,thread_id,host_id,title,active,rank",
    "settings": "key,value",
    "inbox": "id,user_id,chat_id,telegram_message_id,thread_id,host_id,text,state,evidence",
    "outbox": "id,chat_id,thread_id,host_id,text,markup,inbox_id,state,telegram_message_id",
    "notifications": "thread_id,host_id,turn_id,event_type,item_id",
    "outbox_notification_expiry": "outbox_id,expires_at",
    "inbox_finalization": "inbox_id,finalized_at",
}


class SetupError(Exception):
    pass


def setup_config(codex_state, config):
    now_ms = time.time_ns() // 1_000_000
    try:
        with closing(read_only(codex_state / "state_5.sqlite")) as db:
            rows = sidebar_rows(db)
        with closing(read_only(codex_state / "thread_history_1.sqlite")) as history:
            recent_events(history, {}, {"activated_at_ms": now_ms}, now_ms)
    except (OSError, sqlite3.Error):
        raise SetupError("Open a supported Codex Desktop app and complete a task in a sidebar project chat, then retry. The local Codex databases are unavailable or incompatible.") from None

    if config is not None:
        return config
    if not rows:
        raise SetupError("Open a project in the Codex Desktop sidebar, send a message in a project chat, then retry.")
    creators = {(row["creator_account_id"], row["creator_user_id"]) for row in rows}
    if len(creators) != 1 or not all(map(nonempty, next(iter(creators)))):
        raise SetupError("Codex Desktop sidebar ownership is ambiguous. Use a sidebar with chats from one signed-in Codex account and retry.")
    config = {"activated_at_ms": now_ms, "owner": list(next(iter(creators)))}
    config["seed"] = eligible_threads(rows, config)
    return config


def inspect_state(state):
    try:
        config = read_config(state)
    except FileNotFoundError:
        config = None

    path = state / "queue.sqlite3"
    try:
        info = path.lstat()
    except FileNotFoundError:
        if config is not None:
            raise SetupError("An existing Codex alert configuration has no queue. Restore its matching queue before retrying.") from None
        return config, False
    if not stat.S_ISREG(info.st_mode):
        raise SetupError("The existing Codex Telegram queue must be a private regular file.")
    if os.name == "nt":
        fcntl.verify_private(path)
    elif info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise SetupError("The existing Codex Telegram queue must be a private regular file.")

    with closing(read_only(path)) as db:
        db.execute("BEGIN")
        for table, columns in QUEUE_COLUMNS.items():
            db.execute(f"SELECT {columns} FROM {table} LIMIT 0").close()
        floor = activation_floor(db)
        if floor is None or floor < 0:
            raise SetupError("The existing Codex Telegram queue has no valid dispatch activation.")
        if config is None:
            # An interrupted fresh setup can leave only an empty activated queue.
            for table in QUEUE_COLUMNS:
                where = "WHERE key NOT IN (?, 'telegram_finalization_baseline')" if table == "settings" else ""
                parameters = (ACTIVATION_KEY,) if where else ()
                if floor != 0 or db.execute(f"SELECT 1 FROM {table} {where} LIMIT 1", parameters).fetchone():
                    raise SetupError("An existing Codex Telegram queue has no alert configuration. Restore its matching configuration before retrying.")
    return config, True


def initialize(state, codex_state):
    private_config_path(state, create=True)
    path = state / "bootstrap.lock"
    if os.name == "nt":
        fd = fcntl.open_lock(path)
    else:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "rb") as lock:
        if os.name != "nt":
            info = os.fstat(lock.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise SetupError("The Codex Telegram setup lock must be a private regular file.")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        existing, has_queue = inspect_state(state)
        if existing is not None:
            return
        config = setup_config(codex_state, existing)
        if not has_queue:
            # Publish a complete queue before the alerts file marks setup ready.
            with tempfile.TemporaryDirectory(dir=state) as directory:
                staging = Path(directory)
                if os.name == "nt":
                    # Queue creates this child with the bridge's Windows ACL.
                    staging /= "queue"
                queue = Queue(staging)
                with closing(queue.db):
                    activate(queue)
                publish_file(staging / "queue.sqlite3", state / "queue.sqlite3")
        config["activated_at_ms"] = time.time_ns() // 1_000_000
        save_config(state, config)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Validate requirements without saving state")
    args = parser.parse_args(argv)
    try:
        placeholders = (type(telegram_transport.OWNER_ID) is int and telegram_transport.OWNER_ID == 0
                        and telegram_transport.BOT_USERNAME == "")
        if not (args.check and placeholders):
            telegram_transport.require_configuration()
        locate_codex_cli()
        config, _ = inspect_state(STATE)
        setup_config(CODEX_STATE, config)
        if not args.check and config is None:
            old_umask = os.umask(0o077) if os.name != "nt" else None
            try:
                initialize(STATE, CODEX_STATE)
            finally:
                if old_umask is not None:
                    os.umask(old_umask)
    except (NativeError, RuntimeError, SetupError) as error:
        print(f"codex setup: {error}", file=sys.stderr)
        return 1
    except BlockingIOError:
        print("codex setup: Another Codex Telegram setup is running. Retry when it finishes.", file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error, TypeError, ValueError):
        print("codex setup: Codex Telegram state could not be verified. Check access to the local app and private bridge state.", file=sys.stderr)
        return 1
    print("Codex Telegram prerequisites verified." if args.check else "Codex Telegram setup is ready.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
