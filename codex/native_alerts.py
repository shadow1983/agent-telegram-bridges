"""Queue Telegram alerts for verified local Codex sidebar chats."""

import argparse
from contextlib import closing
import json
import ntpath
import os
from pathlib import Path, PureWindowsPath
import re
import sqlite3
import stat
import sys
import tempfile
import time
from typing import NamedTuple

from native_content import DEFAULT_TITLE, INPUT_LIMIT, decision_text, public_item, safe_title
from native_queue import Queue, STATE, telegram_origin
from telegram_transport import require_configuration

if os.name == "nt":
    import winbridge

CODEX_STATE = Path.home() / ".codex"
CONFIG_NAME = "alerts.json"
RECOVERY_MS = 5 * 60 * 1000

VISIBLE_THREADS = """
    SELECT DISTINCT t.id, t.name, t.originator, t.thread_source, t.creator_account_id, t.creator_user_id,
           p.id AS project_id, p.name AS project_name, r.path AS root, p.position, t.recency_at_ms,
           (t.name=t.preview OR t.name=t.first_user_message) AS name_is_prompt
    FROM projects AS p
    JOIN project_roots AS r ON r.project_id=p.id
    JOIN threads AS t ON t.cwd=r.path COLLATE BINARY
    WHERE p.id<>'' AND {root_predicate} AND t.id<>'' AND t.archived=0 AND t.preview<>'' AND t.source='vscode'
      AND t.attached_thread_parent_id IS NULL AND t.agent_path IS NULL
      AND t.agent_nickname IS NULL AND t.agent_role IS NULL
      AND t.originator='Codex Desktop'
      AND t.thread_source IN ('user','agent_created_thread')
      AND (t.project_id=p.id OR (t.project_id IS NULL AND NOT EXISTS (
          SELECT 1 FROM project_roots AS other
          WHERE other.path=r.path COLLATE BINARY AND other.project_id<>p.id
      )))
    ORDER BY p.position, t.recency_at_ms DESC, t.id
"""

EVENTS = """
    WITH candidate_turns AS MATERIALIZED (
        SELECT thread_id, turn_id, status, completed_at, first_user_item_id, final_agent_item_id
        FROM thread_turns
        WHERE thread_id=:thread_id
          AND (
              (status='completed' AND typeof(completed_at)='integer'
               AND completed_at > :after_s AND completed_at <= :now_s)
              OR (status='inProgress' AND final_agent_item_id IS NULL)
          )
    ), recent_turns AS (
        SELECT t.*, u.rollout_ordinal AS user_ordinal
        FROM candidate_turns AS t
        JOIN thread_items AS u ON (u.thread_id,u.turn_id,u.item_id)=
            (t.thread_id,t.turn_id,t.first_user_item_id)
        WHERE t.turn_id<>'' AND t.first_user_item_id<>'' AND u.item_type='userMessage'
    )
    SELECT t.thread_id, t.turn_id, 'completed', '', t.completed_at * 1000, f.item_json
    FROM recent_turns AS t
    JOIN thread_items AS f ON (f.thread_id,f.turn_id,f.item_id)=
        (t.thread_id,t.turn_id,t.final_agent_item_id)
    WHERE t.status='completed'
      AND f.item_id<>'' AND f.item_type='agentMessage' AND f.rollout_ordinal > t.user_ordinal
      AND CASE WHEN json_valid(f.item_json) THEN
          json_extract(f.item_json,'$.phase')='final_answer'
          AND coalesce(json_type(f.item_json,'$.questions'),'null') IN ('null','array')
          AND coalesce(json_array_length(f.item_json,'$.questions'),0)=0
      END
    UNION ALL
    SELECT t.thread_id, t.turn_id, 'decision', q.item_id, q.created_at_ms, q.item_json
    FROM recent_turns AS t
    JOIN thread_items AS q ON (q.thread_id,q.turn_id)=(t.thread_id,t.turn_id)
    WHERE t.status='inProgress' AND q.item_id<>'' AND q.rollout_ordinal > t.user_ordinal
      AND typeof(q.created_at_ms)='integer' AND q.created_at_ms > :after_ms AND q.created_at_ms <= :now_ms
      AND q.item_type='agentMessage'
      AND CASE WHEN json_valid(q.item_json) THEN
          json_extract(q.item_json,'$.delivery')='async'
          AND json_extract(q.item_json,'$.phase')='final_answer'
          AND json_array_length(q.item_json,'$.questions')>0
      END
      AND NOT EXISTS (
          SELECT 1 FROM thread_items AS u
          WHERE u.thread_id=q.thread_id AND u.item_type='userMessage'
            AND u.rollout_ordinal > q.rollout_ordinal
      )
"""


class AlertEvent(NamedTuple):
    thread_id: str
    turn_id: str
    event_type: str
    item_id: str
    occurred_at_ms: int
    text: str | None


def read_only(path):
    db = sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=2)
    db.row_factory = sqlite3.Row
    return db


def windows_project_root(value):
    """Accept native drive-absolute spellings without Windows path aliases."""
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z]:[/\\][^:<>\"|?*\x00-\x1f]*", value):
        return False
    is_reserved = getattr(ntpath, "isreserved", None)
    return all(not part or (not part.endswith((".", " "))
                            and not (is_reserved(part) if is_reserved else PureWindowsPath(part).is_reserved()))
               for part in re.split(r"[/\\]", value[3:]))


def sidebar_rows(db, *, windows=os.name == "nt"):
    if windows:
        db.create_function("native_project_root", 1, windows_project_root, deterministic=True)
    predicate = "native_project_root(r.path)" if windows else "r.path LIKE '/%'"
    return db.execute(VISIBLE_THREADS.format(root_predicate=predicate)).fetchall()


def read_queue(queue_state):
    path = queue_state / "queue.sqlite3"
    if os.name == "nt":
        winbridge.verify_private(queue_state)
        winbridge.verify_private(path)
    return read_only(path)


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate history item field")
    return result


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def eligible_threads(rows, config):
    routes = {}
    for row in rows:
        if [row["creator_account_id"], row["creator_user_id"]] != config["owner"]:
            continue
        project = safe_title(row["project_name"])
        if project == DEFAULT_TITLE:
            project = safe_title(Path(row["root"]).name)
        chat = DEFAULT_TITLE if row["name_is_prompt"] else safe_title(row["name"])
        title = project
        if project == DEFAULT_TITLE:
            title = chat
        elif chat != DEFAULT_TITLE and chat.casefold() != project.casefold():
            combined = safe_title(f"{project} · {chat}")
            if combined != DEFAULT_TITLE:
                title = combined
        routes[row["id"]] = title
    return routes


def current_routes(queue_state, codex_state=CODEX_STATE):
    config = read_config(queue_state)
    with closing(read_only(codex_state / "state_5.sqlite")) as state:
        return eligible_threads(sidebar_rows(state), config)


def activate(rows, seed_rows, anchor_id, now_ms, router_thread_id=None):
    seed = {}
    if not isinstance(seed_rows, list):
        raise ValueError("Expected an array of local routes")
    for row in seed_rows:
        if (
            not isinstance(row, dict) or row.get("host_id") != "local"
            or not nonempty(row.get("thread_id")) or not nonempty(row.get("title"))
            or row["thread_id"] in seed
        ):
            raise ValueError("Invalid seed route")
        seed[row["thread_id"]] = row["title"]
    if router_thread_id is not None and (
        not nonempty(router_thread_id) or router_thread_id not in seed
    ):
        raise ValueError("The router must be a verified seed route")
    anchor = next((row for row in rows if row["id"] == anchor_id), None)
    if (
        anchor_id not in seed or anchor is None or anchor["originator"] != "Codex Desktop"
        or anchor["thread_source"] not in ("user", "agent_created_thread")
        or not nonempty(anchor["creator_account_id"]) or not nonempty(anchor["creator_user_id"])
    ):
        raise ValueError("No verified owner anchor")
    config = {
        "activated_at_ms": now_ms,
        "owner": [anchor["creator_account_id"], anchor["creator_user_id"]],
        "seed": seed,
    }
    routes = eligible_threads(rows, config)
    if not seed.keys() <= routes.keys():
        raise ValueError("Seed includes ineligible or missing routes")
    if router_thread_id is not None:
        config["router_thread_id"] = router_thread_id
    return config, routes


def private_config_path(queue_state, *, create=False):
    if os.name == "nt":
        if create:
            winbridge.private_dir(queue_state)
        else:
            winbridge.verify_private(queue_state)
        if not stat.S_ISDIR(queue_state.lstat().st_mode):
            raise ValueError("Alert state directory must be private")
        return queue_state / CONFIG_NAME
    if create:
        queue_state.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory = queue_state.lstat()
    if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.getuid() or directory.st_mode & 0o077:
        raise ValueError("Alert state directory must be private")
    return queue_state / CONFIG_NAME


def publish_file(source, destination):
    # Both operations fail if the destination already exists.
    if os.name == "nt":
        os.rename(source, destination)
    else:
        os.link(source, destination)


def save_config(queue_state, config):
    path = private_config_path(queue_state, create=True)
    windows = os.name == "nt"
    tmp = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=queue_state, delete=not windows)
    pending = Path(tmp.name)
    try:
        with tmp:
            json.dump(config, tmp, ensure_ascii=False)
            tmp.flush()
            os.fsync(tmp.fileno())
            if not windows:
                publish_file(pending, path)
        if windows:
            winbridge.verify_private(pending)
            publish_file(pending, path)
    finally:
        if windows:
            pending.unlink(missing_ok=True)


def read_config(queue_state):
    path = private_config_path(queue_state)
    if os.name == "nt":
        winbridge.verify_path(path)
        flags = os.O_BINARY
    else:
        flags = os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(path, os.O_RDONLY | flags)
    with os.fdopen(fd, "r", encoding="utf-8") as config_file:
        info = os.fstat(config_file.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Alert configuration must be private")
        if os.name == "nt":
            winbridge.verify_private(config_file)
        elif info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Alert configuration must be private")
        config = json.load(config_file)
    if not isinstance(config, dict):
        raise ValueError("Invalid alert configuration")
    cutoff, owner, seed = (config.get(key) for key in ("activated_at_ms", "owner", "seed"))
    if (
        type(cutoff) is not int or cutoff <= 0
        or not isinstance(owner, list) or len(owner) != 2 or not all(map(nonempty, owner))
        or not isinstance(seed, dict) or not seed
        or any(not nonempty(key) or not nonempty(title) for key, title in seed.items())
    ):
        raise ValueError("Invalid alert configuration")
    if "router_thread_id" in config:
        router_thread_id = config["router_thread_id"]
        if not nonempty(router_thread_id) or router_thread_id not in seed:
            raise ValueError("Invalid alert router configuration")
    return config


def recent_events(history, routes, config, now_ms):
    cutoff = max(config["activated_at_ms"], now_ms - RECOVERY_MS)
    # Completion timestamps have second precision. Exclude the cutoff second.
    params = {
        "after_s": cutoff // 1000,
        "now_s": now_ms // 1000,
        "after_ms": cutoff,
        "now_ms": now_ms,
    }
    router_thread_id = config.get("router_thread_id")
    scanned_threads = [thread_id for thread_id in routes if thread_id != router_thread_id]
    # A schema failure must stop the tick even when there are no chats to scan.
    if not scanned_threads:
        history.execute(EVENTS, params | {"thread_id": ""}).close()
        return []
    events = []
    for thread_id in scanned_threads:
        for thread, turn, kind, item, occurred, content in history.execute(
            EVENTS, params | {"thread_id": thread_id}
        ):
            if not isinstance(content, str) or len(content) > INPUT_LIMIT * 6:
                continue
            try:
                native_item = json.loads(content, object_pairs_hook=unique_object)
            except (ValueError, RecursionError):
                continue
            if not public_item(native_item):
                continue
            if kind == "decision":
                value = decision_text(native_item.get("questions"))
            else:
                value = native_item.get("text")
            events.append(AlertEvent(thread, turn, kind, item, occurred, value))
    return events


def active_registry(db):
    return [dict(row) for row in db.execute("""
        SELECT thread_id, host_id, title FROM registry
        WHERE active=1 AND host_id='local' ORDER BY rank,route
    """)]


def sync_routes(queue, routes):
    # Reconcile this host while preserving route IDs for unchanged thread/host pairs.
    current = {r["thread_id"]: r["title"] for r in active_registry(queue.db)}
    if current != routes:
        queue._replace_registry(
            [{"thread_id": thread, "host_id": "local", "title": title} for thread, title in routes.items()],
            "local",
        )
        queue._stale_requests("local")


def can_notify(db, event):
    thread_id, turn_id, event_type, item_id, _, _ = event
    if db.execute("""
        SELECT 1 FROM notifications
        WHERE thread_id=? AND host_id='local' AND turn_id=? AND event_type=? AND item_id=?
    """, (thread_id, turn_id, event_type, item_id)).fetchone():
        return False
    return not telegram_origin(
        db, thread_id, "local", turn_id,
        ambiguous_after=(event.occurred_at_ms - RECOVERY_MS) / 1000,
    )


def check_queue(queue_state, events):
    with closing(read_queue(queue_state)) as db:
        active = {r["thread_id"]: r["title"] for r in active_registry(db)}
        candidates = [event for event in events if can_notify(db, event)]
    return active, candidates


def poll(queue_state, routes, active, candidates, history):
    from native_dispatch import resolve_local

    queue = Queue(queue_state)
    with closing(queue.db):
        if routes != active or candidates:
            with queue.db:
                # Route changes, ingress dedupe, claims, and their outbox rows share the write lock.
                queue.db.execute("BEGIN IMMEDIATE")
                sync_routes(queue, routes)
                for event in candidates:
                    if can_notify(queue.db, event):
                        queue.notify(
                            event.thread_id, "local", event.turn_id, event.event_type, event.item_id,
                            expires_at=(event.occurred_at_ms + RECOVERY_MS) / 1000, text=event.text or "",
                        )
        if routes:
            resolve_local(queue, history, routes)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=STATE)
    parser.add_argument("--codex-state", type=Path, default=CODEX_STATE)
    actions = parser.add_subparsers(dest="action", required=True)
    initialize = actions.add_parser("initialize", help="Read official local chat routes as a JSON array from stdin")
    initialize.add_argument("--anchor-thread-id", required=True)
    initialize.add_argument("--router-thread-id", help="Exclude this verified local router from proactive alerts")
    initialize.add_argument("--dry-run", action="store_true", help="Validate the seed without saving it")
    actions.add_parser("validate", help="Count eligible routes and candidate alerts without writing")
    actions.add_parser("poll", help="Refresh routes and queue supported alerts")
    args = parser.parse_args(argv)
    try:
        require_configuration()
    except RuntimeError as error:
        print(str(error), file=sys.stderr)
        return 1
    if os.name != "nt":
        os.umask(0o077)
    try:
        now_ms = time.time_ns() // 1_000_000
        config = None if args.action == "initialize" else read_config(args.state)
        with closing(read_only(args.codex_state / "state_5.sqlite")) as state:
            state.execute("BEGIN")
            rows = sidebar_rows(state)
            if config is not None:
                routes = eligible_threads(rows, config)
        if config is None:
            config, routes = activate(
                rows, json.load(sys.stdin), args.anchor_thread_id, now_ms, args.router_thread_id
            )
            with closing(read_only(args.codex_state / "thread_history_1.sqlite")) as history:
                recent_events(history, {}, config, now_ms)
            if not args.dry_run:
                config["activated_at_ms"] = time.time_ns() // 1_000_000
                save_config(args.state, config)
            print(json.dumps({"seed": len(config["seed"]), "eligible": len(routes)}))
            return 0
        with closing(read_only(args.codex_state / "thread_history_1.sqlite")) as history:
            history.execute("BEGIN")
            events = recent_events(history, routes, config, now_ms)
            active, candidates = check_queue(args.state, events)
            if args.action == "poll":
                poll(args.state, routes, active, candidates, history)
            else:
                print(json.dumps({
                    "seed": len(config["seed"]),
                    "eligible": len(routes),
                    "active_eligible": len(routes.keys() & active.keys()),
                    "completed_candidates": sum(event.event_type == "completed" for event in candidates),
                    "decision_candidates": sum(event.event_type == "decision" for event in candidates),
                }))
    except (OSError, RuntimeError, sqlite3.Error, ValueError):
        print("Codex Telegram alerts could not verify or process local state.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
