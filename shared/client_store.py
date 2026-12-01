"""Store each adapter's native session bindings in one table."""

import sqlite3
import time

from .settings import AGENTS, DATA, Problem
from .timestamps import timestamp


SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    chat INTEGER NOT NULL,
    session_id TEXT UNIQUE,
    active INTEGER NOT NULL DEFAULT 1,
    bound_at TEXT,
    managed INTEGER NOT NULL DEFAULT 0,
    pinned INTEGER NOT NULL DEFAULT 0,
    accepted_through INTEGER NOT NULL DEFAULT 0,
    note TEXT,
    note_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_session ON sessions(chat) WHERE active=1;
"""


def open_client_db(account):
    path = client_db_path(account)
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=10)
    try:
        connection.executescript(SCHEMA)
        migrations = {"accepted_through", "pinned"}
        columns = {column[1] for column in connection.execute("PRAGMA table_info(sessions)")}
        if migrations - columns:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                columns = {column[1] for column in connection.execute("PRAGMA table_info(sessions)")}
                for column in sorted(migrations - columns):
                    connection.execute(f"ALTER TABLE sessions ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")
    except sqlite3.Error:
        connection.close()
        raise
    return connection


def client_db_path(account):
    if account not in AGENTS:
        raise Problem("Bluebell Agent 身份不存在。")
    return DATA / "clients" / account / "client.sqlite3"


def bind(db, chat, session_id, *, schema="main", pinned=False):
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    sessions = f"{schema}.sessions"
    previous = db.execute(f"SELECT chat FROM {sessions} WHERE session_id=?", (session_id,)).fetchone()
    if previous and previous[0] != chat:
        raise Problem("该客户端会话已经绑定到另一个群。", 409)
    note = db.execute(f"SELECT note,note_at FROM {sessions} WHERE chat=? AND active=1", (chat,)).fetchone()
    db.execute(f"DELETE FROM {sessions} WHERE chat=? AND bound_at IS NULL AND session_id IS NOT ?",
               (chat, session_id))
    db.execute(f"""
        UPDATE {sessions} SET active=0, note=NULL, note_at=NULL
        WHERE chat=? AND active=1 AND session_id<>?
    """, (chat, session_id))
    db.execute(f"""
        INSERT INTO {sessions} (chat,session_id,bound_at,note,note_at,pinned) VALUES (?,?,?,?,?,?)
        ON CONFLICT(session_id) DO UPDATE SET active=1, bound_at=excluded.bound_at,
                                             note=excluded.note, note_at=excluded.note_at,
                                             pinned=MAX(sessions.pinned,excluded.pinned)
        """, (chat, session_id, timestamp(time.time()), *(note or (None, None)), int(pinned)))
