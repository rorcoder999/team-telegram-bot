"""SQLite persistence: captured group messages and AI conversation turns.

Deliberately synchronous. Writes are single-row and sub-millisecond, so pushing
them through a thread pool would cost more than it saves.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from dataclasses import dataclass

import config

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_conn: sqlite3.Connection | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id   INTEGER NOT NULL,
    thread_id INTEGER,
    user_id   INTEGER,
    author    TEXT,
    text      TEXT NOT NULL,
    ts        REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_topic ON messages (chat_id, thread_id, id);

CREATE TABLE IF NOT EXISTS turns (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id   INTEGER NOT NULL,
    thread_id INTEGER,
    role      TEXT NOT NULL,
    content   TEXT NOT NULL,
    ts        REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_turns_topic ON turns (chat_id, thread_id, id);

CREATE TABLE IF NOT EXISTS reminders (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    topic      TEXT,
    text       TEXT NOT NULL,
    due_ts     REAL NOT NULL,
    created_by INTEGER,
    created_at REAL NOT NULL,
    fired      INTEGER NOT NULL DEFAULT 0,
    repeat     TEXT NOT NULL DEFAULT 'once',
    target     TEXT NOT NULL DEFAULT 'group'
);
CREATE INDEX IF NOT EXISTS idx_reminders_due ON reminders (fired, due_ts);

CREATE TABLE IF NOT EXISTS tasks (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    assignee   TEXT,
    text       TEXT NOT NULL,
    due_ts     REAL,
    topic      TEXT,
    created_by INTEGER,
    created_at REAL NOT NULL,
    done       INTEGER NOT NULL DEFAULT 0,
    done_at    REAL
);
CREATE INDEX IF NOT EXISTS idx_tasks_open ON tasks (done, due_ts);

CREATE TABLE IF NOT EXISTS facts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    text       TEXT NOT NULL,
    tags       TEXT,
    created_by INTEGER,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS deadlines (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL,
    due_ts     REAL NOT NULL,
    created_by INTEGER,
    created_at REAL NOT NULL,
    alerted    TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_deadlines_due ON deadlines (due_ts);

CREATE TABLE IF NOT EXISTS documents (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id     INTEGER NOT NULL,
    thread_id   INTEGER,
    filename    TEXT NOT NULL,
    text        TEXT NOT NULL,
    uploaded_by INTEGER,
    author      TEXT,
    uploaded_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_documents_recent ON documents (id DESC);
"""

# Columns added after the first release, applied to databases already in use.
MIGRATIONS = {
    "reminders": {
        "repeat": "TEXT NOT NULL DEFAULT 'once'",
        # 'group' posts to the team topic; 'dm' goes only to whoever asked.
        "target": "TEXT NOT NULL DEFAULT 'group'",
    },
    "deadlines": {
        # Comma-separated days-before values already announced, so a restart
        # does not re-send a countdown the team has already seen.
        "alerted": "TEXT NOT NULL DEFAULT ''",
    },
}


def _migrate(conn: sqlite3.Connection) -> None:
    for table, columns in MIGRATIONS.items():
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        for name, spec in columns.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {spec}")
                logger.info("Migrated %s: added %s", table, name)
    conn.commit()


@dataclass(frozen=True, slots=True)
class StoredMessage:
    author: str
    text: str
    ts: float


@dataclass(frozen=True, slots=True)
class Reminder:
    id: int
    topic: str | None
    text: str
    due_ts: float
    created_by: int | None
    repeat: str = "once"
    target: str = "group"


@dataclass(frozen=True, slots=True)
class Fact:
    id: int
    text: str
    tags: str | None


@dataclass(frozen=True, slots=True)
class Deadline:
    id: int
    name: str
    due_ts: float
    alerted: str = ""

    def already_alerted(self, days_before: int) -> bool:
        return str(days_before) in self.alerted.split(",")


@dataclass(frozen=True, slots=True)
class Document:
    id: int
    filename: str
    author: str | None
    uploaded_at: float
    excerpt: str = ""


@dataclass(frozen=True, slots=True)
class Task:
    id: int
    assignee: str | None
    text: str
    due_ts: float | None
    topic: str | None
    done: bool


def connect() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        _conn = sqlite3.connect(config.DB_PATH, check_same_thread=False)
        _conn.executescript(SCHEMA)
        _conn.commit()
        _migrate(_conn)
        logger.info("Opened database at %s", config.DB_PATH)
    return _conn


def close() -> None:
    global _conn
    with _lock:
        if _conn is not None:
            _conn.close()
            _conn = None


def _key(thread_id: int | None) -> int:
    """Treat the General topic (None) as 0 so it groups like any other."""
    return thread_id or 0


def record_message(
    chat_id: int,
    thread_id: int | None,
    user_id: int | None,
    author: str,
    text: str,
) -> None:
    """Save a group message so /summary has something to work with."""
    if not text.strip():
        return
    with _lock:
        conn = connect()
        conn.execute(
            "INSERT INTO messages (chat_id, thread_id, user_id, author, text, ts)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (chat_id, _key(thread_id), user_id, author, text, time.time()),
        )
        # Keep only the newest SUMMARY_WINDOW rows for this topic.
        conn.execute(
            "DELETE FROM messages WHERE chat_id = ? AND thread_id = ? AND id NOT IN"
            " (SELECT id FROM messages WHERE chat_id = ? AND thread_id = ?"
            "  ORDER BY id DESC LIMIT ?)",
            (chat_id, _key(thread_id), chat_id, _key(thread_id), config.SUMMARY_WINDOW),
        )
        conn.commit()


def recent_messages(
    chat_id: int, thread_id: int | None, limit: int
) -> list[StoredMessage]:
    with _lock:
        conn = connect()
        rows = conn.execute(
            "SELECT author, text, ts FROM messages"
            " WHERE chat_id = ? AND thread_id = ? ORDER BY id DESC LIMIT ?",
            (chat_id, _key(thread_id), limit),
        ).fetchall()
    return [StoredMessage(author=r[0], text=r[1], ts=r[2]) for r in reversed(rows)]


def add_turn(chat_id: int, thread_id: int | None, role: str, content: str) -> None:
    """Append one side of an AI exchange and trim to the context window."""
    with _lock:
        conn = connect()
        conn.execute(
            "INSERT INTO turns (chat_id, thread_id, role, content, ts)"
            " VALUES (?, ?, ?, ?, ?)",
            (chat_id, _key(thread_id), role, content, time.time()),
        )
        conn.execute(
            "DELETE FROM turns WHERE chat_id = ? AND thread_id = ? AND id NOT IN"
            " (SELECT id FROM turns WHERE chat_id = ? AND thread_id = ?"
            "  ORDER BY id DESC LIMIT ?)",
            (
                chat_id,
                _key(thread_id),
                chat_id,
                _key(thread_id),
                config.MAX_CONTEXT_TURNS * 2,
            ),
        )
        conn.commit()


def context_turns(chat_id: int, thread_id: int | None) -> list[dict[str, str]]:
    with _lock:
        conn = connect()
        rows = conn.execute(
            "SELECT role, content FROM turns"
            " WHERE chat_id = ? AND thread_id = ? ORDER BY id ASC",
            (chat_id, _key(thread_id)),
        ).fetchall()
    return [{"role": r[0], "content": r[1]} for r in rows]


def add_reminder(
    topic: str | None,
    text: str,
    due_ts: float,
    created_by: int | None,
    repeat: str = "once",
    target: str = "group",
) -> int:
    with _lock:
        conn = connect()
        cur = conn.execute(
            "INSERT INTO reminders"
            " (topic, text, due_ts, created_by, created_at, repeat, target)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (topic, text, due_ts, created_by, time.time(), repeat, target),
        )
        conn.commit()
        return int(cur.lastrowid)


def pending_reminders() -> list[Reminder]:
    """Everything not yet fired, oldest due first — used to rebuild the queue."""
    with _lock:
        conn = connect()
        rows = conn.execute(
            "SELECT id, topic, text, due_ts, created_by, repeat, target FROM reminders"
            " WHERE fired = 0 ORDER BY due_ts ASC"
        ).fetchall()
    return [Reminder(*row) for row in rows]


def get_reminder(reminder_id: int) -> Reminder | None:
    with _lock:
        conn = connect()
        row = conn.execute(
            "SELECT id, topic, text, due_ts, created_by, repeat, target FROM reminders"
            " WHERE id = ?",
            (reminder_id,),
        ).fetchone()
    return Reminder(*row) if row else None


def mark_reminder_fired(reminder_id: int) -> None:
    with _lock:
        conn = connect()
        conn.execute("UPDATE reminders SET fired = 1 WHERE id = ?", (reminder_id,))
        conn.commit()


def reschedule_reminder(reminder_id: int, next_due_ts: float) -> None:
    """Move a repeating reminder to its next occurrence."""
    with _lock:
        conn = connect()
        conn.execute(
            "UPDATE reminders SET due_ts = ? WHERE id = ?", (next_due_ts, reminder_id)
        )
        conn.commit()


# --- tasks -------------------------------------------------------------------


def add_task(
    assignee: str | None,
    text: str,
    due_ts: float | None,
    topic: str | None,
    created_by: int | None,
) -> int:
    with _lock:
        conn = connect()
        cur = conn.execute(
            "INSERT INTO tasks (assignee, text, due_ts, topic, created_by, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (assignee, text, due_ts, topic, created_by, time.time()),
        )
        conn.commit()
        return int(cur.lastrowid)


def open_tasks(assignee: str | None = None) -> list[Task]:
    """Open tasks, those with a due date first. Optionally for one person."""
    query = (
        "SELECT id, assignee, text, due_ts, topic, done FROM tasks WHERE done = 0"
    )
    params: tuple = ()
    if assignee:
        query += " AND lower(assignee) = lower(?)"
        params = (assignee,)
    query += " ORDER BY due_ts IS NULL, due_ts ASC, id ASC"
    with _lock:
        conn = connect()
        rows = conn.execute(query, params).fetchall()
    return [Task(r[0], r[1], r[2], r[3], r[4], bool(r[5])) for r in rows]


def overdue_tasks(now_ts: float) -> list[Task]:
    with _lock:
        conn = connect()
        rows = conn.execute(
            "SELECT id, assignee, text, due_ts, topic, done FROM tasks"
            " WHERE done = 0 AND due_ts IS NOT NULL AND due_ts < ?"
            " ORDER BY due_ts ASC",
            (now_ts,),
        ).fetchall()
    return [Task(r[0], r[1], r[2], r[3], r[4], bool(r[5])) for r in rows]


def get_task(task_id: int) -> Task | None:
    with _lock:
        conn = connect()
        row = conn.execute(
            "SELECT id, assignee, text, due_ts, topic, done FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
    return Task(row[0], row[1], row[2], row[3], row[4], bool(row[5])) if row else None


def add_fact(text: str, tags: str | None, created_by: int | None) -> int:
    with _lock:
        conn = connect()
        cur = conn.execute(
            "INSERT INTO facts (text, tags, created_by, created_at) VALUES (?, ?, ?, ?)",
            (text, tags, created_by, time.time()),
        )
        conn.commit()
        return int(cur.lastrowid)


def search_facts(query: str = "", limit: int = 20) -> list[Fact]:
    """Keyword search over remembered facts.

    Each word must appear somewhere in the text or tags. Deliberately simple —
    at this scale a LIKE scan beats introducing an embedding store.
    """
    words = [w for w in (query or "").split() if len(w) > 1]
    sql = "SELECT id, text, tags FROM facts"
    params: list = []
    if words:
        sql += " WHERE " + " AND ".join(
            ["(text LIKE ? OR ifnull(tags,'') LIKE ?)"] * len(words)
        )
        for word in words:
            params += [f"%{word}%", f"%{word}%"]
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(limit)

    with _lock:
        conn = connect()
        rows = conn.execute(sql, params).fetchall()
    return [Fact(*row) for row in rows]


def delete_fact(fact_id: int) -> bool:
    with _lock:
        conn = connect()
        cur = conn.execute("DELETE FROM facts WHERE id = ?", (fact_id,))
        conn.commit()
        return cur.rowcount > 0


def add_deadline(name: str, due_ts: float, created_by: int | None) -> int:
    with _lock:
        conn = connect()
        cur = conn.execute(
            "INSERT INTO deadlines (name, due_ts, created_by, created_at)"
            " VALUES (?, ?, ?, ?)",
            (name, due_ts, created_by, time.time()),
        )
        conn.commit()
        return int(cur.lastrowid)


def upcoming_deadlines(after_ts: float | None = None) -> list[Deadline]:
    sql = "SELECT id, name, due_ts, alerted FROM deadlines"
    params: tuple = ()
    if after_ts is not None:
        sql += " WHERE due_ts >= ?"
        params = (after_ts,)
    sql += " ORDER BY due_ts ASC"
    with _lock:
        conn = connect()
        rows = conn.execute(sql, params).fetchall()
    return [Deadline(*row) for row in rows]


def mark_deadline_alerted(deadline_id: int, days_before: int) -> None:
    """Record that the countdown for `days_before` has been announced.

    Appended rather than overwritten so each threshold is remembered
    independently, and re-running the sweep is a no-op.
    """
    with _lock:
        conn = connect()
        row = conn.execute(
            "SELECT alerted FROM deadlines WHERE id = ?", (deadline_id,)
        ).fetchone()
        if row is None:
            return
        marks = [m for m in (row[0] or "").split(",") if m]
        if str(days_before) in marks:
            return
        marks.append(str(days_before))
        conn.execute(
            "UPDATE deadlines SET alerted = ? WHERE id = ?",
            (",".join(marks), deadline_id),
        )
        conn.commit()


def delete_deadline(deadline_id: int) -> bool:
    with _lock:
        conn = connect()
        cur = conn.execute("DELETE FROM deadlines WHERE id = ?", (deadline_id,))
        conn.commit()
        return cur.rowcount > 0


def _excerpt_around(text: str, words: list[str], width: int = 160) -> str:
    """A snippet centred on the first matching word, for search results."""
    lowered = text.lower()
    position = -1
    for word in words:
        position = lowered.find(word.lower())
        if position >= 0:
            break
    if position < 0:
        snippet = text[:width]
        return snippet + ("…" if len(text) > width else "")

    start = max(0, position - width // 3)
    end = min(len(text), start + width)
    snippet = text[start:end].replace("\n", " ").strip()
    return ("…" if start > 0 else "") + snippet + ("…" if end < len(text) else "")


def add_document(
    chat_id: int,
    thread_id: int | None,
    filename: str,
    text: str,
    uploaded_by: int | None,
    author: str | None,
) -> int:
    """Persist extracted document text so /search can find it later."""
    with _lock:
        conn = connect()
        cur = conn.execute(
            "INSERT INTO documents"
            " (chat_id, thread_id, filename, text, uploaded_by, author, uploaded_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                chat_id,
                thread_id,
                filename,
                text[: config.DOC_TEXT_LIMIT],
                uploaded_by,
                author,
                time.time(),
            ),
        )
        conn.commit()
        return int(cur.lastrowid)


def search_documents(query: str = "", limit: int = 8) -> list[Document]:
    """Keyword search over stored document text and filenames.

    Same deliberate LIKE scan as search_facts — at a team's document volume it
    is faster than maintaining an index, and it needs no extra dependency.
    """
    words = [w for w in (query or "").split() if len(w) > 1]
    sql = "SELECT id, filename, author, uploaded_at, text FROM documents"
    params: list = []
    if words:
        sql += " WHERE " + " AND ".join(
            ["(text LIKE ? OR filename LIKE ?)"] * len(words)
        )
        for word in words:
            params += [f"%{word}%", f"%{word}%"]
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(limit)

    with _lock:
        conn = connect()
        rows = conn.execute(sql, params).fetchall()
    return [
        Document(row[0], row[1], row[2], row[3], _excerpt_around(row[4], words))
        for row in rows
    ]


def document_count() -> int:
    with _lock:
        conn = connect()
        return int(conn.execute("SELECT count(*) FROM documents").fetchone()[0])


def search_messages(
    chat_id: int, query: str, limit: int = 8, thread_id: int | None = None
) -> list[StoredMessage]:
    """Keyword search over captured group messages, newest first.

    thread_id=None searches every topic; pass one to stay inside a topic.
    """
    words = [w for w in (query or "").split() if len(w) > 1]
    if not words:
        return []

    sql = "SELECT author, text, ts FROM messages WHERE chat_id = ?"
    params: list = [chat_id]
    if thread_id is not None:
        sql += " AND thread_id = ?"
        params.append(_key(thread_id))
    sql += " AND " + " AND ".join(["text LIKE ?"] * len(words))
    params += [f"%{word}%" for word in words]
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(limit)

    with _lock:
        conn = connect()
        rows = conn.execute(sql, params).fetchall()
    return [StoredMessage(*row) for row in rows]


def complete_task(task_id: int) -> bool:
    with _lock:
        conn = connect()
        cur = conn.execute(
            "UPDATE tasks SET done = 1, done_at = ? WHERE id = ? AND done = 0",
            (time.time(), task_id),
        )
        conn.commit()
        return cur.rowcount > 0


def cancel_reminder(reminder_id: int) -> bool:
    with _lock:
        conn = connect()
        cur = conn.execute(
            "DELETE FROM reminders WHERE id = ? AND fired = 0", (reminder_id,)
        )
        conn.commit()
        return cur.rowcount > 0


def clear_context(chat_id: int, thread_id: int | None) -> int:
    with _lock:
        conn = connect()
        cur = conn.execute(
            "DELETE FROM turns WHERE chat_id = ? AND thread_id = ?",
            (chat_id, _key(thread_id)),
        )
        conn.commit()
        return cur.rowcount
