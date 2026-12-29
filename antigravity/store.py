"""Private SQLite state store for the Antigravity Telegram bridge."""

from contextlib import contextmanager
import json
import os
import sqlite3
import stat
import time
from pathlib import Path
from uuid import uuid4

if os.name == "nt":
    import winbridge

DEFAULT_STATE = Path.home() / ".local/state/antigravity-telegram-bridge"


def ensure_private_dir(path):
    """Create and verify a private directory."""
    if os.name == "nt":
        try:
            return winbridge.private_dir(path)
        except OSError:
            raise RuntimeError("Antigravity state directory must be private.") from None
    target = Path(path)
    try:
        pre_stat = os.lstat(target)
    except FileNotFoundError:
        target.mkdir(mode=0o700, parents=True, exist_ok=True)
    else:
        if not stat.S_ISDIR(pre_stat.st_mode):
            raise RuntimeError("State directory must be a real directory (not a symlink)")
    dir_stat = os.lstat(target)
    if not stat.S_ISDIR(dir_stat.st_mode):
        raise RuntimeError("State directory must be a real directory (not a symlink)")
    if dir_stat.st_uid != os.getuid():
        raise RuntimeError("State directory must be owned by current user")
    if dir_stat.st_mode & 0o077:
        raise RuntimeError("State directory must be private (mode 0700)")
    return target


def verify_private_fd(fd, label="File"):
    """Verify an open file descriptor refers to a private regular file."""
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        raise RuntimeError(f"{label} must be a regular file")
    if os.name == "nt":
        try:
            winbridge.verify_private(fd)
        except OSError:
            raise RuntimeError(f"{label} must be private.") from None
        return
    if st.st_uid != os.getuid():
        raise RuntimeError(f"{label} must be owned by current user")
    if st.st_mode & 0o077:
        raise RuntimeError(f"{label} must be private (mode 0600)")


class Store:
    """Durable private SQLite state store."""

    def __init__(self, state_dir=DEFAULT_STATE):
        self.state_dir = ensure_private_dir(state_dir)

        self.db_path = self.state_dir / "state.sqlite3"
        try:
            if os.name == "nt":
                winbridge.verify_path(self.db_path)
                flags = os.O_BINARY
            else:
                flags = os.O_NOFOLLOW
            fd = os.open(self.db_path, os.O_CREAT | os.O_RDONLY | flags, 0o600)
        except OSError as err:
            raise RuntimeError(f"State database cannot be opened safely: {err}") from None
        with os.fdopen(fd, "rb") as handle:
            verify_private_fd(handle.fileno(), "State database")

        self.db = sqlite3.connect(self.db_path, timeout=10.0)
        self.db.row_factory = sqlite3.Row
        self._tx_depth = 0
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            );
            CREATE TABLE IF NOT EXISTS routes (
                route TEXT PRIMARY KEY,
                conversation_id TEXT UNIQUE NOT NULL,
                project_id TEXT,
                project_name TEXT,
                title TEXT,
                updated_at INTEGER
            );
            CREATE TABLE IF NOT EXISTS project_routes (
                route TEXT PRIMARY KEY,
                project_id TEXT UNIQUE NOT NULL,
                name TEXT
            );
            CREATE TABLE IF NOT EXISTS inbox (
                id INTEGER PRIMARY KEY,
                user_id INTEGER,
                chat_id INTEGER,
                telegram_message_id INTEGER,
                conversation_id TEXT,
                text TEXT,
                state TEXT DEFAULT 'new',
                baseline_step INTEGER DEFAULT -1,
                dispatched_at REAL,
                evidence TEXT,
                UNIQUE(chat_id, telegram_message_id)
            );
            CREATE TABLE IF NOT EXISTS outbox (
                id INTEGER PRIMARY KEY,
                chat_id INTEGER,
                conversation_id TEXT,
                text TEXT,
                markup TEXT,
                inbox_id INTEGER,
                state TEXT DEFAULT 'ready',
                telegram_message_id INTEGER
            );
            CREATE TABLE IF NOT EXISTS proactive_state (
                conversation_id TEXT PRIMARY KEY,
                last_run_state TEXT,
                last_user_step INTEGER DEFAULT -1,
                last_notified_user_step INTEGER DEFAULT -1,
                last_notified_step INTEGER DEFAULT -1,
                notified_questions TEXT DEFAULT '[]',
                updated_at INTEGER
            );
            """
        )

    @contextmanager
    def transaction(self):
        """Run a database block inside the active transaction or start a new one."""
        if self._tx_depth > 0 or self.db.in_transaction:
            self._tx_depth += 1
            try:
                yield
            finally:
                self._tx_depth -= 1
        else:
            self._tx_depth += 1
            try:
                with self.db:
                    yield
            finally:
                self._tx_depth -= 1

    def close(self):
        """Close the underlying SQLite connection."""
        self.db.close()

    def setting(self, key, default=None):
        """Return a stored setting value or default if missing."""
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        if row is None or row["value"] is None:
            return default
        return row["value"]

    def set_setting(self, key, value):
        """Persist a setting key/value pair."""
        stored = None if value is None else str(value)
        with self.transaction():
            self.db.execute(
                "INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)",
                (key, stored),
            )

    def upsert_route(self, conversation_id, project_id="", project_name="", title=""):
        """Insert or update a conversation route while keeping existing callback token stable."""
        if not isinstance(conversation_id, str) or not conversation_id.strip():
            raise ValueError("conversation_id must be a non-empty string")
        now = int(time.time())
        with self.transaction():
            existing = self.db.execute(
                "SELECT route FROM routes WHERE conversation_id=?",
                (conversation_id,),
            ).fetchone()
            if existing is not None:
                route = existing["route"]
                self.db.execute(
                    """
                    UPDATE routes
                    SET project_id=?, project_name=?, title=?, updated_at=?
                    WHERE conversation_id=?
                    """,
                    (project_id or "", project_name or "", title or "", now, conversation_id),
                )
                return route
            route = uuid4().hex
            self.db.execute(
                """
                INSERT INTO routes(route, conversation_id, project_id, project_name, title, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (route, conversation_id, project_id or "", project_name or "", title or "", now),
            )
            return route

    def get_conversation_by_route(self, route):
        """Look up conversation route metadata by opaque callback route token."""
        if not isinstance(route, str) or not route:
            return None
        row = self.db.execute("SELECT * FROM routes WHERE route=?", (route,)).fetchone()
        return dict(row) if row is not None else None

    def get_conversation_meta(self, conversation_id):
        """Look up stored route metadata by Antigravity conversation_id."""
        if not isinstance(conversation_id, str) or not conversation_id:
            return None
        row = self.db.execute(
            "SELECT * FROM routes WHERE conversation_id=?",
            (conversation_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    def upsert_project_route(self, project_id, name=""):
        """Insert or update a project route while keeping existing callback token stable."""
        if not isinstance(project_id, str) or not project_id.strip():
            raise ValueError("project_id must be a non-empty string")
        with self.transaction():
            existing = self.db.execute(
                "SELECT route FROM project_routes WHERE project_id=?",
                (project_id,),
            ).fetchone()
            if existing is not None:
                route = existing["route"]
                self.db.execute(
                    "UPDATE project_routes SET name=? WHERE project_id=?",
                    (name or "", project_id),
                )
                return route
            route = uuid4().hex
            self.db.execute(
                "INSERT INTO project_routes(route, project_id, name) VALUES (?, ?, ?)",
                (route, project_id, name or ""),
            )
            return route

    def get_project_by_route(self, route):
        """Look up project metadata by opaque project callback route token."""
        if not isinstance(route, str) or not route:
            return None
        row = self.db.execute("SELECT * FROM project_routes WHERE route=?", (route,)).fetchone()
        return dict(row) if row is not None else None

    def enqueue_inbox(self, user_id, chat_id, telegram_message_id, conversation_id, text):
        """Insert a new user prompt into inbox, deduplicated by (chat_id, telegram_message_id)."""
        with self.transaction():
            row = self.db.execute(
                """
                INSERT INTO inbox(user_id, chat_id, telegram_message_id, conversation_id, text, state)
                VALUES (?, ?, ?, ?, ?, 'new')
                ON CONFLICT(chat_id, telegram_message_id) DO NOTHING
                RETURNING id
                """,
                (user_id, chat_id, telegram_message_id, conversation_id, text),
            ).fetchone()
        return row["id"] if row is not None else None

    def next_pending(self):
        """Return the oldest pending inbox row whose conversation has no in-flight delivery."""
        row = self.db.execute(
            """
            SELECT * FROM inbox AS candidate
            WHERE state='new'
              AND NOT EXISTS (
                  SELECT 1 FROM inbox AS active
                  WHERE active.state IN ('claimed', 'delivered')
                    AND active.conversation_id=candidate.conversation_id
              )
            ORDER BY id
            LIMIT 1
            """
        ).fetchone()
        return dict(row) if row is not None else None

    def _merge_evidence(self, current_raw, update_data):
        base = {}
        if isinstance(current_raw, str) and current_raw.strip():
            try:
                parsed = json.loads(current_raw)
                if isinstance(parsed, dict):
                    base = parsed
            except ValueError:
                base = {"raw": current_raw}
        if isinstance(update_data, dict):
            base.update(update_data)
        elif update_data is not None:
            base["error"] = str(update_data)
        return json.dumps(base, ensure_ascii=False)

    def mark_claimed(self, inbox_id, baseline_step, evidence=None):
        """Mark a pending inbox item as claimed before dispatching to Antigravity."""
        with self.transaction():
            row = self.db.execute(
                """
                UPDATE inbox
                SET state='claimed', baseline_step=?, dispatched_at=?, evidence=?
                WHERE id=? AND state='new'
                RETURNING id
                """,
                (
                    int(baseline_step),
                    time.time(),
                    json.dumps(evidence if evidence is not None else {}, ensure_ascii=False),
                    inbox_id,
                ),
            ).fetchone()
        return row is not None

    def mark_delivered(self, inbox_id, baseline_step=None, evidence=None):
        """Mark a claimed or pending inbox item as delivered with baseline step and receipt."""
        with self.transaction():
            existing = self.db.execute(
                """
                SELECT state, baseline_step, dispatched_at, evidence
                FROM inbox
                WHERE id=? AND state IN ('claimed', 'new')
                """,
                (inbox_id,),
            ).fetchone()
            if existing is None:
                return False
            new_baseline = (
                int(baseline_step)
                if baseline_step is not None
                else existing["baseline_step"]
            )
            new_dispatched = (
                existing["dispatched_at"]
                if existing["dispatched_at"] is not None
                else time.time()
            )
            if evidence is None:
                new_evidence = existing["evidence"] if existing["evidence"] is not None else "{}"
            else:
                new_evidence = self._merge_evidence(existing["evidence"], evidence)
            self.db.execute(
                """
                UPDATE inbox
                SET state='delivered', baseline_step=?, dispatched_at=?, evidence=?
                WHERE id=?
                """,
                (new_baseline, new_dispatched, new_evidence, inbox_id),
            )
        return True

    def mark_answered(self, inbox_id, evidence=None):
        """Mark an inbox item as answered."""
        with self.transaction():
            if evidence is None:
                row = self.db.execute(
                    """
                    UPDATE inbox SET state='answered'
                    WHERE id=? AND state IN ('new', 'claimed', 'delivered')
                    RETURNING id
                    """,
                    (inbox_id,),
                ).fetchone()
                return row is not None
            existing = self.db.execute(
                "SELECT evidence FROM inbox WHERE id=? AND state IN ('new', 'claimed', 'delivered')",
                (inbox_id,),
            ).fetchone()
            if existing is None:
                return False
            merged = self._merge_evidence(existing["evidence"], evidence)
            self.db.execute(
                "UPDATE inbox SET state='answered', evidence=? WHERE id=?",
                (merged, inbox_id),
            )
        return True

    def mark_failed(self, inbox_id, reason=None):
        """Mark an inbox item as failed and record failure details in evidence."""
        with self.transaction():
            existing = self.db.execute(
                "SELECT evidence FROM inbox WHERE id=? AND state IN ('new', 'claimed', 'delivered')",
                (inbox_id,),
            ).fetchone()
            if existing is None:
                return False
            merged = self._merge_evidence(existing["evidence"], reason)
            self.db.execute(
                "UPDATE inbox SET state='failed', evidence=? WHERE id=?",
                (merged, inbox_id),
            )
        return True

    def update_evidence(self, inbox_id, evidence):
        """Replace or update JSON evidence on an inbox row."""
        with self.transaction():
            payload = (
                json.dumps(evidence, ensure_ascii=False)
                if isinstance(evidence, dict)
                else json.dumps({"value": evidence}, ensure_ascii=False)
            )
            row = self.db.execute(
                "UPDATE inbox SET evidence=? WHERE id=? RETURNING id",
                (payload, inbox_id),
            ).fetchone()
        return row is not None

    def claimed_rows(self):
        """Return all claimed inbox requests awaiting send confirmation, ordered by id."""
        rows = self.db.execute(
            "SELECT * FROM inbox WHERE state='claimed' ORDER BY id"
        ).fetchall()
        return [dict(row) for row in rows]

    def in_flight(self):
        """Return all claimed or delivered inbox requests awaiting completion, ordered by id."""
        rows = self.db.execute(
            "SELECT * FROM inbox WHERE state IN ('claimed', 'delivered') ORDER BY id"
        ).fetchall()
        return [dict(row) for row in rows]

    def recent_status(self, chat_id=None, limit=8):
        """Return recent inbox requests for status reporting."""
        if chat_id is None:
            rows = self.db.execute(
                "SELECT * FROM inbox ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        else:
            rows = self.db.execute(
                "SELECT * FROM inbox WHERE chat_id=? ORDER BY id DESC LIMIT ?",
                (chat_id, int(limit)),
            ).fetchall()
        return [dict(row) for row in rows]

    def enqueue_outbox(self, chat_id, text, conversation_id=None, markup=None, inbox_id=None):
        """Enqueue a Telegram outbound message."""
        if isinstance(markup, dict):
            serialized_markup = json.dumps(markup, ensure_ascii=False)
        else:
            serialized_markup = markup
        with self.transaction():
            row = self.db.execute(
                """
                INSERT INTO outbox(chat_id, conversation_id, text, markup, inbox_id, state)
                VALUES (?, ?, ?, ?, ?, 'ready')
                RETURNING id
                """,
                (chat_id, conversation_id, text, serialized_markup, inbox_id),
            ).fetchone()
        return row["id"]

    def next_outbox(self):
        """Return the oldest ready outbox item, or None."""
        row = self.db.execute(
            "SELECT * FROM outbox WHERE state='ready' ORDER BY id LIMIT 1"
        ).fetchone()
        return dict(row) if row is not None else None

    def claim_outbox(self, outbox_id):
        """Atomically transition a ready outbox item to claimed before sending."""
        with self.transaction():
            row = self.db.execute(
                "UPDATE outbox SET state='claimed' WHERE id=? AND state='ready' RETURNING id",
                (outbox_id,),
            ).fetchone()
        return row is not None

    def mark_outbox_sent(self, outbox_id, telegram_message_id):
        """Record successful Telegram delivery and its message_id."""
        with self.transaction():
            row = self.db.execute(
                """
                UPDATE outbox SET state='sent', telegram_message_id=?
                WHERE id=? AND state IN ('ready', 'claimed')
                RETURNING id
                """,
                (telegram_message_id, outbox_id),
            ).fetchone()
        return row is not None

    def mark_outbox_failed(self, outbox_id):
        """Mark an unsent outbox row as failed."""
        with self.transaction():
            row = self.db.execute(
                """
                UPDATE outbox SET state='failed'
                WHERE id=? AND state IN ('ready', 'claimed')
                RETURNING id
                """,
                (outbox_id,),
            ).fetchone()
        return row is not None

    def conversation_for_bot_message(self, chat_id, telegram_message_id):
        """Resolve the original Antigravity conversation_id for a sent bot message."""
        if telegram_message_id is None:
            return None
        row = self.db.execute(
            """
            SELECT conversation_id FROM outbox
            WHERE chat_id=? AND telegram_message_id=? AND state='sent'
              AND conversation_id IS NOT NULL AND conversation_id != ''
            ORDER BY id DESC
            LIMIT 1
            """,
            (chat_id, telegram_message_id),
        ).fetchone()
        return row["conversation_id"] if row is not None else None

    def has_active_work(self):
        """Return True if any inbox or ready outbox work requires fast polling."""
        row = self.db.execute(
            """
            SELECT 1 FROM inbox WHERE state IN ('new', 'claimed', 'delivered')
            UNION ALL
            SELECT 1 FROM outbox WHERE state='ready'
            LIMIT 1
            """
        ).fetchone()
        return row is not None

    @staticmethod
    def _parse_int_list(raw):
        if isinstance(raw, list):
            items = raw
        elif isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
            except ValueError:
                return []
            items = parsed if isinstance(parsed, list) else []
        else:
            return []
        return sorted({item for item in items if type(item) is int})

    @staticmethod
    def _parse_evidence_dict(raw):
        if isinstance(raw, dict):
            return raw
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return parsed
            except ValueError:
                pass
        return {}

    def get_proactive_state(self, conversation_id):
        """Return stored proactive notification state for conversation_id, or None."""
        if not isinstance(conversation_id, str) or not conversation_id:
            return None
        row = self.db.execute(
            "SELECT * FROM proactive_state WHERE conversation_id=?",
            (conversation_id,),
        ).fetchone()
        if row is None:
            return None
        return {
            "conversation_id": row["conversation_id"],
            "last_run_state": row["last_run_state"] or "",
            "last_user_step": int(row["last_user_step"]) if row["last_user_step"] is not None else -1,
            "last_notified_user_step": (
                int(row["last_notified_user_step"])
                if row["last_notified_user_step"] is not None
                else -1
            ),
            "last_notified_step": (
                int(row["last_notified_step"]) if row["last_notified_step"] is not None else -1
            ),
            "notified_questions": self._parse_int_list(row["notified_questions"]),
            "updated_at": row["updated_at"],
        }

    def upsert_proactive_state(
        self,
        conversation_id,
        last_run_state="",
        last_user_step=-1,
        last_notified_user_step=-1,
        last_notified_step=-1,
        notified_questions=(),
    ):
        """Insert or update proactive notification state for conversation_id."""
        if not isinstance(conversation_id, str) or not conversation_id.strip():
            raise ValueError("conversation_id must be a non-empty string")
        normalized_q = sorted(
            {item for item in (notified_questions or ()) if type(item) is int}
        )
        now = int(time.time())
        with self.transaction():
            self.db.execute(
                """
                INSERT INTO proactive_state(
                    conversation_id,
                    last_run_state,
                    last_user_step,
                    last_notified_user_step,
                    last_notified_step,
                    notified_questions,
                    updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(conversation_id) DO UPDATE SET
                    last_run_state=excluded.last_run_state,
                    last_user_step=excluded.last_user_step,
                    last_notified_user_step=excluded.last_notified_user_step,
                    last_notified_step=excluded.last_notified_step,
                    notified_questions=excluded.notified_questions,
                    updated_at=excluded.updated_at
                """,
                (
                    conversation_id,
                    last_run_state or "",
                    int(last_user_step),
                    int(last_notified_user_step),
                    int(last_notified_step),
                    json.dumps(normalized_q),
                    now,
                ),
            )

    def list_proactive_conversation_ids(self):
        """Return all conversation IDs tracked in proactive_state."""
        rows = self.db.execute(
            "SELECT conversation_id FROM proactive_state ORDER BY conversation_id"
        ).fetchall()
        return [row["conversation_id"] for row in rows]

    def has_active_inbox(self, conversation_id):
        """Return True if conversation_id has any new, claimed, or delivered inbox row."""
        row = self.db.execute(
            """
            SELECT 1 FROM inbox
            WHERE conversation_id=? AND state IN ('new', 'claimed', 'delivered')
            LIMIT 1
            """,
            (conversation_id,),
        ).fetchone()
        return row is not None

    def has_active_or_answered_inbox_for_user_step(self, conversation_id, user_step_index):
        """Return True if an answered row matches user_step_index or an in-flight row owns it."""
        if type(user_step_index) is not int:
            return False
        rows = self.db.execute(
            """
            SELECT state, baseline_step, evidence FROM inbox
            WHERE conversation_id=? AND state IN ('claimed', 'delivered', 'answered')
            ORDER BY id DESC
            """,
            (conversation_id,),
        ).fetchall()
        for row in rows:
            state = row["state"]
            if state in ("claimed", "delivered"):
                baseline = row["baseline_step"]
                if type(baseline) is int and baseline < user_step_index:
                    return True
            elif state == "answered":
                evidence = self._parse_evidence_dict(row["evidence"])
                val = evidence.get("user_step_index")
                if type(val) is int and val == user_step_index:
                    return True
        return False

    def has_inbox_question_notified(self, conversation_id, q_step_idx):
        """Return True if any inbox row for conversation_id already notified q_step_idx."""
        if type(q_step_idx) is not int:
            return False
        rows = self.db.execute(
            """
            SELECT evidence FROM inbox
            WHERE conversation_id=? AND evidence IS NOT NULL
            """,
            (conversation_id,),
        ).fetchall()
        for row in rows:
            evidence = self._parse_evidence_dict(row["evidence"])
            notified = evidence.get("notified_questions")
            if isinstance(notified, list) and any(
                type(item) is int and item == q_step_idx for item in notified
            ):
                return True
        return False

    def has_inbox_owning_question(self, conversation_id, q_step_idx):
        """Return True if an inbox row already notified q_step_idx or actively owns it."""
        if type(q_step_idx) is not int:
            return False
        rows = self.db.execute(
            """
            SELECT state, baseline_step, evidence FROM inbox
            WHERE conversation_id=?
            """,
            (conversation_id,),
        ).fetchall()
        for row in rows:
            evidence = self._parse_evidence_dict(row["evidence"])
            notified = evidence.get("notified_questions")
            if isinstance(notified, list) and any(
                type(item) is int and item == q_step_idx for item in notified
            ):
                return True
            if row["state"] in ("claimed", "delivered"):
                baseline = row["baseline_step"]
                if type(baseline) is int and baseline < q_step_idx:
                    return True
        return False
