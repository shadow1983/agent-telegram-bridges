"""Start one newly authorized request in an existing sidebar project chat."""

import argparse
import asyncio
from contextlib import asynccontextmanager, closing, suppress
import json
import os
from pathlib import Path, PureWindowsPath
import re
import sqlite3
import subprocess
import sys
import time
from uuid import UUID

from native_alerts import (
    CODEX_STATE, eligible_threads, read_config, read_only, read_queue, sidebar_rows, windows_project_root,
)
from native_content import format_reply
from native_dispatch import (
    ACTIVATION_KEY, claim, identity, list_requests, record_receipt, request, warn_uncertain,
)
from native_queue import Queue, STATE
from telegram_transport import OWNER_ID, require_configuration

if os.name == "nt":
    import win32api
    import win32file
    import winbridge

APPLICATIONS = Path("/Applications")
CODEX_CLI_PATHS = (
    ("Codex.app", "Contents/Resources/codex"),
    ("Codex.app", "Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"),
    ("ChatGPT.app", "Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"),
    ("ChatGPT.app", "Contents/Resources/codex-cli/bin/codex"),
)
TEMPORARY = 75
RPC_TIMEOUT = 20
TURN_TIMEOUT = 30 * 60
IDLE_TURN_STATES = {"completed", "failed", "interrupted"}


class NativeError(Exception):
    pass


class NativeWriterBusy(NativeError):
    pass


class NativeDecision(NativeError):
    def __init__(self, method, params):
        self.needs_text = method == "item/tool/requestUserInput"
        self.thread_id = params.get("threadId")
        self.turn_id = params.get("turnId")


def activate(queue):
    with queue.db:
        queue.db.execute("BEGIN IMMEDIATE")
        if queue.setting(ACTIVATION_KEY) is not None:
            raise ValueError("Dispatch is already activated")
        floor = queue.db.execute("SELECT coalesce(max(id),0) FROM inbox").fetchone()[0]
        queue.set_setting(ACTIVATION_KEY, json.dumps({"after_id": floor, "at": int(time.time()) + 1}))
        stale = queue.db.execute("""
            UPDATE inbox SET state='stale' WHERE state='new' AND id<=? AND user_id=? AND chat_id=?
        """, (floor, OWNER_ID, OWNER_ID)).rowcount
        if stale:
            queue.output(OWNER_ID, "The queue contained requests before delivery was enabled. You can send new requests now.")


def scope_and_roots(queue_state, codex_state):
    config = read_config(queue_state)
    with closing(read_only(codex_state / "state_5.sqlite")) as state:
        rows = sidebar_rows(state)
    scope = eligible_threads(rows, config)
    roots = {row["id"]: row["root"] for row in rows if row["id"] in scope}
    return scope, roots


def activation_floor(db):
    row = db.execute("SELECT value FROM settings WHERE key=?", (ACTIVATION_KEY,)).fetchone()
    if row is None:
        return None
    activation = json.loads(row["value"])
    if (not isinstance(activation, dict) or type(activation.get("after_id")) is not int
            or activation["after_id"] < 0 or type(activation.get("at")) is not int or activation["at"] <= 0):
        raise ValueError("Invalid dispatch activation")
    return activation["after_id"]


def latest_turn(history, thread_id):
    row = history.execute("""
        SELECT turn_id,status FROM thread_turns
        WHERE thread_id=? ORDER BY rollout_ordinal DESC LIMIT 1
    """, (thread_id,)).fetchone()
    return (row["turn_id"], row["status"]) if row else (None, None)


def pending_requests(queue_state, codex_state):
    with closing(read_queue(queue_state)) as db:
        floor = activation_floor(db)
        if floor is None:
            return []
        scope, _ = scope_and_roots(queue_state, codex_state)
        pending = [row for row in list_requests(db, scope) if row["status"] == "new" and row["id"] > floor]
    if not pending:
        return []
    with closing(read_only(codex_state / "thread_history_1.sqlite")) as history:
        result = []
        for row in pending:
            revision = latest_turn(history, row["thread_id"])
            if revision[1] is None or revision[1] in IDLE_TURN_STATES:
                result.append((row["id"], row["thread_id"], revision))
        return result


def baseline(codex_state, thread_id):
    with closing(read_only(codex_state / "thread_history_1.sqlite")) as history:
        history.execute("BEGIN")
        turn_id, status = latest_turn(history, thread_id)
        if status is not None and status not in IDLE_TURN_STATES:
            raise NativeError("Target is busy")
        items = history.execute("SELECT item_id FROM thread_items WHERE thread_id=? AND turn_id=?",
                                (thread_id, turn_id)).fetchall()
    return {"latest_turn_id": turn_id, "latest_item_ids": [row["item_id"] for row in items],
            "source_thread_id": None}


def writer_already_attached(method, params, error):
    if method != "thread/resume" or not isinstance(error, dict) or error.get("code") != -32600:
        return False
    message = error.get("message")
    thread_id = params.get("threadId")
    if not isinstance(message, str) or not isinstance(thread_id, str) or thread_id not in message:
        return False
    reason = message.lower().strip().rstrip(".")
    return ("already has a live local writer" in reason or "already has an active writer" in reason
            or reason.endswith("is already running"))


class AppServer:
    def __init__(self, process):
        self.process = process
        self.sequence = 0
        self.completed = None

    async def send(self, message):
        self.process.stdin.write(json.dumps(message).encode("utf-8") + b"\n")
        await self.process.stdin.drain()

    async def read(self):
        line = await self.process.stdout.readline()
        if not line:
            raise NativeError("App server disconnected")
        message = json.loads(line)
        if not isinstance(message, dict):
            raise NativeError("Unrecognized app server message")
        params = message.get("params", {})
        if not isinstance(params, dict):
            raise NativeError("Unrecognized app server parameters")
        if "method" in message and "id" in message:
            # A separate App Server connection has no native approval UI.
            raise NativeDecision(message["method"], params)
        if message.get("method") == "turn/completed" and isinstance(params.get("turn"), dict):
            self.completed = (params.get("threadId"), params["turn"].get("id"))
        return message

    async def call(self, method, params):
        self.sequence += 1
        id = self.sequence
        async with asyncio.timeout(RPC_TIMEOUT):
            await self.send({"id": id, "method": method, "params": params})
            while True:
                message = await self.read()
                if message.get("id") == id:
                    if writer_already_attached(method, params, message.get("error")):
                        raise NativeWriterBusy("The existing Codex client owns this thread")
                    if not isinstance(message.get("result"), dict) or "error" in message:
                        raise NativeError("Codex declined the operation")
                    return message["result"]

    async def await_turn(self, thread_id, turn_id):
        async with asyncio.timeout(TURN_TIMEOUT):
            while self.completed != (thread_id, turn_id):
                await self.read()


def windows_local_path(value):
    if not windows_project_root(value):
        return False
    try:
        if win32file.GetDriveType(value[:2] + "\\") != win32file.DRIVE_FIXED:
            return False
        winbridge.verify_path(Path(value))
    except OSError:
        return False
    return True


def windows_cli_candidates():
    local = os.environ.get("LOCALAPPDATA", "")
    if windows_local_path(local):
        directory = Path(local) / "OpenAI/Codex/bin"
        # Desktop stages bundled executables in its own per-user version cache.
        if windows_local_path(str(directory)):
            for candidate in directory.glob("*/codex.exe"):
                if re.fullmatch(r"[0-9a-fA-F]{16}", candidate.parent.name):
                    try:
                        changed = candidate.parent.lstat().st_mtime_ns
                    except OSError:
                        continue
                    yield candidate, changed
            yield directory / "codex.exe", 0


def windows_store_candidates():
    shell = Path(win32api.GetSystemDirectory()) / "WindowsPowerShell/v1.0/powershell.exe"
    command = (
        "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); "
        "ConvertTo-Json -InputObject @(Get-AppxPackage -Name OpenAI.Codex | "
        "Where-Object PublisherId -EQ '2p2nqsd0c76g0' | Sort-Object Version -Descending | "
        "Select-Object -ExpandProperty InstallLocation) -Compress"
    )
    try:
        result = subprocess.run(
            [str(shell), "-NoProfile", "-NonInteractive", "-Command", command],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            cwd=shell.parent, creationflags=subprocess.CREATE_NO_WINDOW, timeout=15, check=True,
        )
        locations = json.loads(result.stdout.decode("utf-8"))
    except (OSError, subprocess.SubprocessError, ValueError):
        return
    if isinstance(locations, list):
        for location in locations:
            if windows_project_root(location):
                package = Path(location)
                if (package.parent.name.casefold() == "windowsapps"
                        and re.fullmatch(r"OpenAI\.Codex_[\d.]+_[a-z0-9]+__2p2nqsd0c76g0",
                                         package.name, re.IGNORECASE | re.ASCII)):
                    yield package / "app/resources/codex.exe"


def usable_windows_cli(candidate):
    if not windows_local_path(str(candidate)) or candidate.name.casefold() != "codex.exe":
        return False
    try:
        if not candidate.is_file():
            return False
        result = subprocess.run(
            [str(candidate), "--version"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, cwd=candidate.parent, creationflags=subprocess.CREATE_NO_WINDOW,
            timeout=8, check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.stdout.startswith(b"codex-cli ")


def locate_codex_cli(applications=APPLICATIONS):
    if os.name == "nt":
        for candidate, _ in sorted(windows_cli_candidates(), key=lambda item: item[1], reverse=True):
            if usable_windows_cli(candidate):
                return candidate
        for candidate in windows_store_candidates():
            if usable_windows_cli(candidate):
                return candidate
        raise NativeError("The bundled Codex CLI is unavailable. Install or repair Codex Desktop for Windows, open it as this user, and rerun setup.")

    for app_name, relative_path in CODEX_CLI_PATHS:
        bundle = applications / app_name
        candidate = bundle / relative_path
        try:
            if bundle.is_symlink():
                continue
            expected_bundle = applications.resolve(strict=True) / app_name
            executable = candidate.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if executable.is_relative_to(expected_bundle) and executable.is_file() and os.access(executable, os.X_OK):
            return candidate
    raise NativeError("Install a supported Codex or ChatGPT desktop app in /Applications.")


@asynccontextmanager
async def app_server(cwd):
    executable = await asyncio.to_thread(locate_codex_cli) if os.name == "nt" else locate_codex_cli()
    process = await asyncio.create_subprocess_exec(
        str(executable), "app-server", "--listen", "stdio://", cwd=cwd,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, limit=4 * 1024 * 1024,
        **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}),
    )
    try:
        yield AppServer(process)
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.terminate()
            try:
                await asyncio.wait_for(process.wait(), 5)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()


def verify_thread(response, thread_id, cwd, states):
    thread = response.get("thread")
    if (not isinstance(thread, dict) or thread.get("id") != thread_id or thread.get("cwd") != cwd
            or thread.get("originator") != "Codex Desktop" or thread.get("ephemeral") is not False
            or thread.get("parentThreadId") or thread.get("attachedToThreadId")
            or thread.get("agentNickname") or thread.get("agentRole")
            or thread.get("canAcceptDirectInput") is False
            or thread.get("status", {}).get("type") not in states):
        raise NativeError("Codex could not confirm the existing idle project chat")


async def verify_idle_thread(server, codex_state, thread_id, cwd):
    init = await server.call("initialize", {
        "clientInfo": {"name": "codex_telegram_bridge", "version": "1.0.0"},
        "capabilities": {"experimentalApi": True},
    })
    home = init.get("codexHome")
    same_home = (windows_project_root(home) and PureWindowsPath(home) == PureWindowsPath(codex_state)
                 if os.name == "nt" else home == str(codex_state))
    if not same_home:
        raise NativeError("App server opened a different Codex home")
    await server.send({"method": "initialized"})
    read = await server.call("thread/read", {"threadId": thread_id, "includeTurns": False})
    verify_thread(read, thread_id, cwd, {"notLoaded", "idle"})


def queued_receipt(result, thread_id, delivery):
    submission = result.get("queuedSubmission")
    client_id = delivery["client_message_id"]
    if (not isinstance(submission, dict) or not identity(submission.get("id"))
            or submission.get("clientUserMessageId") != client_id):
        raise NativeError("No matching native queue receipt")
    content = submission.get("input")
    if not isinstance(content, list) or len(content) != 1 or not isinstance(content[0], dict):
        raise NativeError("No matching native queued text")
    item = content[0]
    # The bundled queue RPC returns snake_case text spans.
    spans = item.keys() - {"type", "text"}
    if (spans not in (set(), {"text_elements"}, {"textElements"}) or item.get("type") != "text"
            or item.get("text") != delivery["prompt"] or any(item[key] != [] for key in spans)):
        raise NativeError("No matching native queued text")
    return {"threadId": thread_id, "submissionId": submission["id"], "clientUserMessageId": client_id}


def notice(queue, scope, route, turn_id, *, needs_text):
    with queue.db:
        queue.db.execute("BEGIN IMMEDIATE")
        if request(queue, scope, **route) is not None:
            if needs_text:
                body = "Codex stopped the request when it needed input in the app. Continue in the Codex chat."
            else:
                body = ("Codex stopped the request pending approval. The action was not performed. "
                        "Repeat the step in the Codex chat.")
            text = format_reply(scope[route["thread_id"]], body, decision=True)
            queue.reply(route["id"], text, {"event_id": "native-approval-" + turn_id, "turn_id": turn_id})


def queued_notice(queue, scope, route):
    with queue.db:
        queue.db.execute("BEGIN IMMEDIATE")
        row = request(queue, scope, **route)
        if row is None or row["state"] != "new":
            return
        text = f"Request #{row['id']} is queued. Codex could not open the chat."
        if not queue.db.execute("SELECT 1 FROM outbox WHERE inbox_id=? AND text=?",
                                (row["id"], text)).fetchone():
            queue.output(OWNER_ID, text, row["thread_id"], row["host_id"], inbox_id=row["id"])


async def start_one(queue, queue_state, codex_state, request_id):
    selected = next((row for row in pending_requests(queue_state, codex_state) if row[0] == request_id), None)
    if selected is None:
        return 0
    _, thread_id, _ = selected
    if str(UUID(thread_id)) != thread_id:
        return TEMPORARY
    scope, roots = scope_and_roots(queue_state, codex_state)
    cwd = roots.get(thread_id)
    if cwd is None or (os.name == "nt" and not windows_local_path(cwd)):
        return TEMPORARY
    if not Path(cwd).is_absolute() or not Path(cwd).is_dir():
        return TEMPORARY
    route = {"id": request_id, "thread_id": thread_id, "host_id": "local"}
    claimed = False
    try:
        async with app_server(cwd) as server:
            await verify_idle_thread(server, codex_state, thread_id, cwd)
            before = baseline(codex_state, thread_id)
            try:
                resume = await server.call("thread/resume", {"threadId": thread_id, "excludeTurns": True})
            except NativeWriterBusy:
                queue_existing = True
            else:
                verify_thread(resume, thread_id, cwd, {"idle"})
                queue_existing = False
            scope, roots = scope_and_roots(queue_state, codex_state)
            snapshot = baseline(codex_state, thread_id)
            if roots.get(thread_id) != cwd or snapshot != before:
                return TEMPORARY
            delivery = claim(queue, scope, **route, baseline=snapshot, transport="app_server")
            if delivery is None:
                return 0
            claimed = True
            send_params = {
                "threadId": thread_id,
                "clientUserMessageId": delivery["client_message_id"],
                "input": [{"type": "text", "text": delivery["prompt"], "textElements": []}],
            }
            if queue_existing:
                added = await server.call("thread/queue/add", send_params)
                receipt = queued_receipt(added, thread_id, delivery)
                if not record_receipt(queue, scope, **route, receipt=receipt):
                    raise NativeError("Queue did not accept the native submission receipt")
                return 0
            result = await server.call("turn/start", send_params)
            turn = result.get("turn")
            returned_id = turn.get("id") if isinstance(turn, dict) else None
            if not identity(returned_id) or returned_id == snapshot["latest_turn_id"]:
                raise NativeError("Codex did not confirm a new turn")
            if not record_receipt(queue, scope, **route, receipt={"threadId": thread_id, "turnId": returned_id}):
                raise NativeError("Queue did not accept the native receipt")
            try:
                await server.await_turn(thread_id, returned_id)
            except NativeDecision as decision:
                if (decision.thread_id, decision.turn_id) != (thread_id, returned_id):
                    raise
                current, _ = scope_and_roots(queue_state, codex_state)
                notice(queue, current, route, returned_id, needs_text=decision.needs_text)
    except (NativeError, OSError, sqlite3.Error, ValueError, TimeoutError):
        if claimed:
            warn_uncertain(queue, scope, route)
        else:
            queued_notice(queue, scope, route)
        return 1 if claimed else TEMPORARY
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=STATE)
    parser.add_argument("--codex-state", type=Path, default=CODEX_STATE)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--request-id", type=int)
    action.add_argument("--activate", action="store_true")
    args = parser.parse_args(argv)
    try:
        require_configuration()
    except RuntimeError as error:
        print(str(error), file=sys.stderr)
        return 1
    if os.name != "nt":
        os.umask(0o077)
    try:
        queue = Queue(args.state)
        with closing(queue.db):
            if args.activate:
                activate(queue)
                return 0
            return asyncio.run(start_one(queue, args.state, args.codex_state, args.request_id))
    except (OSError, sqlite3.Error, TypeError, ValueError, RuntimeError):
        return 1 if args.activate else TEMPORARY


if __name__ == "__main__":
    sys.exit(main())
