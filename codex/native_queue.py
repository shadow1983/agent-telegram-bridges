"""Private durable queue shared by Telegram ingress and the Codex event watcher."""

import argparse
from contextlib import nullcontext
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from uuid import uuid4

from native_content import NOTIFICATION_TEXT, format_notification
from telegram_transport import OWNER_ID, require_configuration

if os.name == "nt":
    import winbridge

STATE = Path.home() / ".local/state/codex-telegram-native"
LOCAL_FRESH_SECONDS = 5 * 60


def telegram_origin(db, thread_id, host_id, turn_id, *, ambiguous_after=None):
    """Report a matching or ambiguous prior Telegram dispatch using routing evidence only."""
    row = db.execute("""
        WITH requests AS (
            SELECT inbox.id, state, CASE WHEN json_valid(evidence) THEN
                CASE WHEN state<>'closed' THEN evidence
                     WHEN json_type(evidence,'$.prior')='object' THEN json_extract(evidence,'$.prior') END
            END AS record,
            COALESCE(finalization.finalized_at, (
                SELECT CAST(value AS REAL) FROM settings WHERE key='telegram_finalization_baseline'
            )) AS finalized_at
            FROM inbox LEFT JOIN inbox_finalization AS finalization ON finalization.inbox_id=inbox.id
            WHERE thread_id=? AND host_id=?
                AND state IN ('claimed','delivered','answered','closed')
        ), links AS (
            SELECT id, json_extract(record,'$.delivery.turnId') AS turn_id FROM requests
            UNION ALL
            SELECT id, json_extract(record,'$.delivery.turn_id') FROM requests
            UNION ALL
            SELECT requests.id, CASE WHEN replies.type='object' THEN json_extract(replies.value,'$.turn_id') END
            FROM requests JOIN json_each(requests.record,'$.replies') AS replies
        )
        SELECT 1 FROM requests AS r
        WHERE r.state IN ('claimed','delivered')
          OR ((? IS NULL OR r.finalized_at IS NULL OR r.finalized_at>=?) AND NOT EXISTS (
              SELECT 1 FROM links AS l
              WHERE l.id=r.id AND typeof(l.turn_id)='text' AND trim(l.turn_id)<>''
          ))
          OR EXISTS (SELECT 1 FROM links AS l WHERE l.id=r.id AND l.turn_id=?)
        LIMIT 1
    """, (thread_id, host_id, ambiguous_after, ambiguous_after, turn_id)).fetchone()
    return row is not None


class Queue:
    def __init__(self, state=STATE):
        self.state = state
        path = state / "queue.sqlite3"
        if os.name == "nt":
            winbridge.private_dir(state)
            winbridge.verify_path(path)
            flags = os.O_BINARY
        else:
            state.mkdir(mode=0o700, parents=True, exist_ok=True)
            if state.is_symlink() or state.stat().st_mode & 0o077:
                raise RuntimeError("Queue directory must be private")
            flags = os.O_NOFOLLOW
        fd = os.open(path, os.O_CREAT | os.O_RDONLY | flags, 0o600)
        with os.fdopen(fd, "rb") as file:
            if os.name == "nt":
                winbridge.verify_private(file)
            elif os.fstat(file.fileno()).st_mode & 0o077:
                raise RuntimeError("Queue database must be private")
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS registry (
                route TEXT PRIMARY KEY, thread_id TEXT, host_id TEXT,
                title TEXT, active INTEGER, rank INTEGER, UNIQUE(thread_id,host_id));
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS inbox (
                id INTEGER PRIMARY KEY, user_id INTEGER, chat_id INTEGER,
                telegram_message_id INTEGER, thread_id TEXT, host_id TEXT, text TEXT,
                state TEXT DEFAULT 'new', evidence TEXT,
                UNIQUE(chat_id, telegram_message_id));
            CREATE TABLE IF NOT EXISTS outbox (
                id INTEGER PRIMARY KEY, chat_id INTEGER, thread_id TEXT, host_id TEXT, text TEXT,
                markup TEXT, inbox_id INTEGER, state TEXT DEFAULT 'ready',
                telegram_message_id INTEGER);
            CREATE TABLE IF NOT EXISTS notifications (
                thread_id TEXT NOT NULL, host_id TEXT NOT NULL, turn_id TEXT NOT NULL,
                event_type TEXT NOT NULL, item_id TEXT NOT NULL,
                PRIMARY KEY(thread_id,host_id,turn_id,event_type,item_id));
            CREATE TABLE IF NOT EXISTS outbox_notification_expiry (
                outbox_id INTEGER PRIMARY KEY, expires_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS inbox_finalization (
                inbox_id INTEGER PRIMARY KEY, finalized_at INTEGER NOT NULL);
            CREATE TRIGGER IF NOT EXISTS record_inbox_finalization
            AFTER UPDATE OF state ON inbox
            WHEN OLD.state<>NEW.state AND NEW.state IN ('answered','closed') BEGIN
                INSERT OR IGNORE INTO inbox_finalization VALUES (NEW.id, CAST(strftime('%s','now') AS INTEGER));
            END;
        """)
        if self.setting("telegram_finalization_baseline") is None:
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO settings VALUES ('telegram_finalization_baseline', ?)",
                                (time.time(),))

    def setting(self, key, default=None):
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_setting(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, value))

    def registry(self, threads, host_id=None):
        with self.db:
            self._replace_registry(threads, host_id)
            self._stale_requests(host_id)

    def _replace_registry(self, threads, host_id):
        if host_id is not None and (not isinstance(host_id, str) or not host_id.strip()):
            raise ValueError("Invalid registry host")
        self.db.execute("UPDATE registry SET active=0 WHERE (? IS NULL OR host_id=?)", (host_id, host_id))
        for rank, thread in enumerate(threads):
            fields = [thread[key] for key in ("thread_id", "host_id", "title")]
            if any(not isinstance(value, str) or not value.strip() for value in fields):
                raise ValueError("Registry entries need thread_id, host_id and title")
            if host_id is not None and thread["host_id"] != host_id:
                raise ValueError("Registry entry does not match the host")
            self.db.execute("""
                INSERT INTO registry VALUES (?,?,?,?,1,?)
                ON CONFLICT(thread_id,host_id) DO UPDATE
                SET title=excluded.title, active=1, rank=excluded.rank
            """, (uuid4().hex, *fields, rank))

    def _stale_requests(self, host_id):
        stale = self.db.execute("""
            UPDATE inbox SET state='stale' WHERE state='new' AND (? IS NULL OR host_id=?)
            AND NOT EXISTS (SELECT 1 FROM registry WHERE active=1
                AND thread_id=inbox.thread_id AND host_id=inbox.host_id)
            RETURNING id,chat_id
        """, (host_id, host_id)).fetchall()
        for row in stale:
            self.output(row["chat_id"], f"Request {row['id']} was saved. Delivery was canceled because the chat is unavailable.")

    def output(self, chat_id, text, thread_id=None, host_id=None, markup=None, inbox_id=None):
        return self.db.execute("""
            INSERT INTO outbox(chat_id,thread_id,host_id,text,markup,inbox_id) VALUES (?,?,?,?,?,?)
        """, (chat_id, thread_id, host_id, text, json.dumps(markup) if markup else None, inbox_id)).lastrowid

    def notify(self, thread_id, host_id, turn_id, event_type, item_id="", *, expires_at=None, text=None):
        if any(not isinstance(value, str) or not value.strip() for value in (thread_id, host_id, turn_id)):
            raise ValueError("Notification needs a thread, host and turn")
        if not isinstance(event_type, str) or event_type not in NOTIFICATION_TEXT:
            raise ValueError("Invalid notification type")
        if not isinstance(item_id, str) or (item_id and (event_type != "decision" or not item_id.strip())):
            raise ValueError("An item identifier is allowed only for decisions")
        if host_id != "local":
            return False
        now = time.time()
        if expires_at is None:
            expires_at = now + LOCAL_FRESH_SECONDS
        elif type(expires_at) not in (int, float) or not 0 < expires_at <= now + LOCAL_FRESH_SECONDS:
            raise ValueError("Invalid local notification deadline")
        if expires_at <= now:
            return False
        with nullcontext() if self.db.in_transaction else self.db:
            return self._enqueue_notification(thread_id, host_id, turn_id, event_type, item_id,
                                              expires_at, text=text)

    def _enqueue_notification(self, thread_id, host_id, turn_id, event_type, item_id, expires_at, *, text=None):
        claim = self.db.execute("""
            INSERT INTO notifications(thread_id,host_id,turn_id,event_type,item_id)
            SELECT thread_id,host_id,?,?,? FROM registry
            WHERE active=1 AND thread_id=? AND host_id=?
            ON CONFLICT DO NOTHING
            RETURNING 1
        """, (turn_id, event_type, item_id, thread_id, host_id)).fetchone()
        if claim is None:
            return False
        message = NOTIFICATION_TEXT[event_type]
        if text is not None:
            title = self.db.execute(
                "SELECT title FROM registry WHERE thread_id=? AND host_id=? AND active=1", (thread_id, host_id)
            ).fetchone()["title"]
            message = format_notification(title, event_type, text)
        outbox_id = self.output(OWNER_ID, message, thread_id, host_id)
        self.db.execute("INSERT INTO outbox_notification_expiry VALUES (?,?)", (outbox_id, expires_at))
        return True

    def claim_output(self):
        if self.db.execute("SELECT 1 FROM outbox WHERE state='ready' LIMIT 1").fetchone() is None:
            return None
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            return self.db.execute("""
                UPDATE outbox SET state=CASE WHEN EXISTS (
                    SELECT 1 FROM outbox_notification_expiry AS expiry WHERE expiry.outbox_id=outbox.id
                    AND (expiry.expires_at<=? OR NOT EXISTS (
                        SELECT 1 FROM registry WHERE active=1
                        AND thread_id=outbox.thread_id AND host_id=outbox.host_id))
                ) THEN 'skipped' ELSE 'claimed' END
                WHERE id=(SELECT id FROM outbox WHERE state='ready' ORDER BY id LIMIT 1)
                RETURNING *
            """, (time.time(),)).fetchone()

    def next_pending(self):
        row = self.db.execute("""
            SELECT * FROM inbox AS candidate WHERE state='new'
            AND EXISTS (SELECT 1 FROM registry WHERE active=1
              AND thread_id=candidate.thread_id AND host_id=candidate.host_id)
            AND NOT EXISTS (SELECT 1 FROM inbox AS running
              WHERE state IN ('claimed','delivered') AND running.thread_id=candidate.thread_id
                AND running.host_id=candidate.host_id)
            ORDER BY id LIMIT 1
        """).fetchone()
        return dict(row) if row else None

    def claim(self, id, evidence=None):
        with self.db:
            row = self.db.execute("""
                UPDATE inbox SET state='claimed', evidence=? WHERE id=? AND state='new'
                AND EXISTS (SELECT 1 FROM registry WHERE active=1
                    AND thread_id=inbox.thread_id AND host_id=inbox.host_id)
                AND NOT EXISTS (SELECT 1 FROM inbox AS running
                    WHERE state IN ('claimed','delivered') AND running.thread_id=inbox.thread_id
                    AND running.host_id=inbox.host_id)
                RETURNING *
            """, (json.dumps(evidence), id)).fetchone()
        return dict(row) if row else None

    def delivered(self, id, evidence):
        if not isinstance(evidence, dict) or not evidence:
            raise ValueError("Native delivery evidence is required")
        with self.db:
            row = self.db.execute("UPDATE inbox SET state=state WHERE id=? AND state='claimed' RETURNING evidence,thread_id", (id,)).fetchone()
            if row is None:
                return False
            if evidence.get("threadId") != row["thread_id"]:
                raise ValueError("Native delivery must confirm the claimed destination")
            record = {"claim": json.loads(row["evidence"]), "delivery": evidence}
            self.db.execute("UPDATE inbox SET state='delivered',evidence=? WHERE id=?",
                            (json.dumps(record), id))
        return True

    def status(self):
        rows = self.db.execute("SELECT * FROM inbox WHERE state IN ('claimed','delivered') ORDER BY id")
        return [dict(row) for row in rows]

    def close_request(self, id, reason):
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("Record a reason for closing the request")
        with self.db:
            row = self.db.execute("""
                UPDATE inbox SET state='closed' WHERE id=? AND state IN ('claimed','delivered')
                RETURNING evidence
            """, (id,)).fetchone()
            if row is None:
                return False
            evidence = {"prior": json.loads(row["evidence"]), "closure": reason}
            self.db.execute("UPDATE inbox SET evidence=? WHERE id=?", (json.dumps(evidence), id))
        return True

    def reply(self, id, text, evidence, final=True):
        if not isinstance(text, str) or not text.strip() or not isinstance(evidence, dict) or not evidence:
            raise ValueError("Reply text and native correlation evidence are required")
        event = evidence.get("event_id")
        if not isinstance(event, str) or not event or not isinstance(final, bool):
            raise ValueError("Each reply needs an event_id and a boolean final marker")
        with self.db:
            # Acquire the write transaction before checking an event for duplicates.
            row = self.db.execute("""
                UPDATE inbox SET state=state WHERE id=? AND state='delivered' RETURNING *
            """, (id,)).fetchone()
            if row is None:
                return False
            record = json.loads(row["evidence"])
            events = record.setdefault("replies", {})
            if event in events:
                return False
            for start in range(0, len(text), 1900):
                self.output(row["chat_id"], text[start:start + 1900],
                            row["thread_id"], row["host_id"], inbox_id=id)
            events[event] = evidence
            self.db.execute("UPDATE inbox SET state=?,evidence=? WHERE id=?",
                            ("answered" if final else "delivered", json.dumps(record), id))
        return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=STATE)
    parser.add_argument("action", choices=("registry", "next-pending", "claim", "mark-delivered",
                                            "status", "enqueue-reply", "enqueue-notification", "close-request"))
    args = parser.parse_args()
    try:
        require_configuration()
    except RuntimeError as error:
        print(str(error), file=sys.stderr)
        return 1
    queue = Queue(args.state)

    def enqueue_notification():
        try:
            envelope = json.load(sys.stdin)
            if not isinstance(envelope, dict) or "text" in envelope:
                raise ValueError("Only the local verifier can attach notification text")
            return queue.notify(**envelope)
        except (TypeError, ValueError):
            parser.error("Invalid notification envelope")

    operations = {"registry": lambda: queue.registry(json.load(sys.stdin), host_id="local"),
                  "next-pending": queue.next_pending,
                  "claim": lambda: queue.claim(**json.load(sys.stdin)),
                  "mark-delivered": lambda: queue.delivered(**json.load(sys.stdin)),
                  "status": queue.status,
                  "close-request": lambda: queue.close_request(**json.load(sys.stdin)),
                  "enqueue-reply": lambda: queue.reply(**json.load(sys.stdin)),
                  "enqueue-notification": enqueue_notification}
    print(json.dumps(operations[args.action](), ensure_ascii=False))


if __name__ == "__main__":
    sys.exit(main())
