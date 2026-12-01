"""Session bindings for the DeepSeek Harness plugin."""

from contextlib import closing
from uuid import uuid4

from shared.settings import Problem, number, string
from backend.store import agent_settings

from ..runtime import bind, local_db


def next_delivery(dispatch, skip_chats):
    pending = dispatch("dsh", "inbox", {"limit": 1, "skip_chats": skip_chats})
    if not pending:
        return None
    message = pending[0]
    chat = message["chat"]
    settings = agent_settings("dsh", chat)
    with closing(local_db("dsh")) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT session_id,managed FROM sessions WHERE chat=? AND active=1", (chat,)).fetchone()
        if row and row[0]:
            return {"message": message, "session_id": row[0], "can_create": bool(row[1]), "settings": settings}
        session = str(uuid4())
        db.execute("""
            INSERT INTO sessions (chat,session_id,managed) VALUES (?,?,1)
            ON CONFLICT(chat) WHERE active=1 DO UPDATE SET session_id=excluded.session_id, managed=1
        """, (chat, session))
        return {"message": message, "session_id": session, "can_create": True, "settings": settings}


def record_session(dispatch, args):
    chat = number(args.get("chat"), 1)
    session = string(args.get("session_id"), 128)
    rooms = dispatch("dsh", "conversations", {})
    if not any(room["id"] == chat and room["bucket"] != "deleted" for room in rooms):
        raise Problem("群聊不存在或已删除。", 409)
    with closing(local_db("dsh")) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT session_id,bound_at FROM sessions WHERE chat=? AND active=1", (chat,)).fetchone()
        if not row or not row[0]:
            raise Problem("找不到待绑定的 dsh 会话。", 409)
        if row[0] != session:
            raise Problem("dsh 会话绑定已更换，稍后重试。", 409)
        if row[1] is None:
            bind(db, chat, session)
    return {}
