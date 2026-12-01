"""Local Bluebell accounts, conversations, and message storage."""

from base64 import b64decode
from binascii import Error as Base64Error
from contextlib import closing, contextmanager
import hashlib
import json
import os
import sqlite3
import time

from shared.client_store import bind, client_db_path, open_client_db
from shared.settings import AGENTS, DATA, Problem, enabled_agents, number, require_enabled_agent, string
from shared.timestamps import timestamp


SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS display_profiles (
    account TEXT PRIMARY KEY REFERENCES accounts(id), display_name TEXT NOT NULL, avatar TEXT
);
CREATE TABLE IF NOT EXISTS agent_introductions (
    account TEXT PRIMARY KEY REFERENCES accounts(id), introduction TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chats (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, owner TEXT NOT NULL REFERENCES accounts(id),
    bucket TEXT NOT NULL DEFAULT 'active', reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL, request_id TEXT, UNIQUE(owner, request_id)
);
CREATE TABLE IF NOT EXISTS members (
    chat INTEGER NOT NULL REFERENCES chats(id), account TEXT NOT NULL REFERENCES accounts(id),
    joined_after INTEGER NOT NULL, cursor INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (chat, account)
);
CREATE TABLE IF NOT EXISTS agent_defaults (
    account TEXT PRIMARY KEY REFERENCES accounts(id), model TEXT, effort TEXT
);
CREATE TABLE IF NOT EXISTS group_agent_settings (
    chat INTEGER NOT NULL, account TEXT NOT NULL, model TEXT, effort TEXT,
    PRIMARY KEY (chat, account), FOREIGN KEY (chat, account) REFERENCES members(chat, account)
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY, chat INTEGER NOT NULL REFERENCES chats(id),
    sender TEXT NOT NULL REFERENCES accounts(id), body TEXT NOT NULL,
    sent_at TEXT NOT NULL, request_id TEXT, mention TEXT REFERENCES accounts(id),
    UNIQUE(sender, request_id)
);
CREATE TABLE IF NOT EXISTS message_mentions (
    message INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    account TEXT NOT NULL REFERENCES accounts(id), position INTEGER NOT NULL,
    PRIMARY KEY (message, account)
);
CREATE INDEX IF NOT EXISTS chat_messages ON messages(chat, id);
CREATE INDEX IF NOT EXISTS account_chats ON members(account, chat);
CREATE INDEX IF NOT EXISTS sender_messages ON messages(sender, sent_at);
"""
# The first recipient is stored on the message. Additional recipients share its message ID.
MENTION_WHERE = """(m.mention IS NULL OR m.mention=u.account OR EXISTS (
                     SELECT 1 FROM message_mentions mm WHERE mm.message=m.id AND mm.account=u.account))"""
INBOX_WHERE = f"""m.sender<>? AND c.bucket<>'deleted' AND EXISTS (
                 SELECT 1 FROM members u WHERE u.chat=m.chat AND u.account=?
                 AND {MENTION_WHERE}
                 AND m.id>u.joined_after AND m.id>COALESCE(?,u.cursor))"""


@contextmanager
def database(write=False):
    with closing(sqlite3.connect(DATA / "chat.sqlite3", timeout=10)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        with db:
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db


def initialize():
    enabled_agents()
    DATA.mkdir(parents=True, exist_ok=True)
    with database(True) as db:
        for statement in SCHEMA.split(";"):
            if statement.strip():
                db.execute(statement)
        db.executemany("""INSERT INTO accounts(id,name,kind) VALUES (?,?,?)
                       ON CONFLICT(id) DO UPDATE SET name=excluded.name
                       WHERE accounts.kind=excluded.kind AND accounts.name<>excluded.name""",
                       [(account, name, "agent") for account, name in AGENTS.items()])
        db.execute("INSERT OR IGNORE INTO accounts(id,name,kind) VALUES ('user','user','user')")


def members_for(db, chat):
    return [dict(row) for row in db.execute("""
        SELECT a.id, a.name, a.kind FROM accounts a JOIN members m ON m.account=a.id
        WHERE m.chat=? ORDER BY a.kind DESC, a.name
        """, (chat,))]


def require_member(db, account, chat):
    row = db.execute("""
        SELECT c.* FROM chats c JOIN members m ON m.chat=c.id
        WHERE c.id=? AND m.account=?
        """, (chat, account)).fetchone()
    if row is None:
        raise Problem("会话不存在或当前账号无权访问。", 404)
    return row


def add_members(db, chat, accounts):
    if not isinstance(accounts, list) or not 1 <= len(accounts) <= 50:
        raise Problem("请选择 1–50 位联系人。")
    joined_after = db.execute("SELECT COALESCE(MAX(id),0) FROM messages").fetchone()[0]
    for account in accounts:
        account = string(account, 40)
        require_enabled_agent(account)
        if not db.execute("SELECT 1 FROM accounts WHERE id=?", (account,)).fetchone():
            raise Problem(f"找不到联系人 {account}。", 404)
        added = db.execute("INSERT OR IGNORE INTO members(chat,account,joined_after) VALUES (?,?,?)",
                           (chat, account, joined_after)).rowcount
        if added and account in AGENTS:
            db.execute("""INSERT INTO group_agent_settings(chat,account,model,effort)
                          SELECT ?,account,model,effort FROM agent_defaults WHERE account=?""", (chat, account))


def agent_settings(account, chat=None):
    with database() as db:
        if chat is None:
            row = db.execute("SELECT model,effort FROM agent_defaults WHERE account=?", (account,)).fetchone()
        else:
            row = db.execute("SELECT model,effort FROM group_agent_settings WHERE chat=? AND account=?",
                             (chat, account)).fetchone()
        return dict(row) if row else None


def save_agent_settings(account, chat, model, effort):
    with database(True) as db:
        if chat is None:
            db.execute("""INSERT INTO agent_defaults(account,model,effort) VALUES (?,?,?)
                          ON CONFLICT(account) DO UPDATE SET model=excluded.model,effort=excluded.effort""",
                       (account, model, effort))
        else:
            if require_member(db, account, chat)["bucket"] == "deleted":
                raise Problem("群聊已删除。", 409)
            db.execute("""INSERT INTO group_agent_settings(chat,account,model,effort) VALUES (?,?,?,?)
                          ON CONFLICT(chat,account) DO UPDATE SET model=excluded.model,effort=excluded.effort""",
                       (chat, account, model, effort))
    return {"model": model, "effort": effort}


def message_list(db, where, params, limit, descending=False):
    order = "DESC" if descending else "ASC"
    rows = [dict(row) for row in db.execute(f"""
        SELECT m.id, m.chat, m.sender, a.name AS sender_name, a.kind AS sender_kind,
               m.body, m.sent_at, c.name AS chat_name, m.mention, target.name AS mention_name
        FROM messages m JOIN accounts a ON a.id=m.sender JOIN chats c ON c.id=m.chat
        LEFT JOIN accounts target ON target.id=m.mention
        WHERE {where} ORDER BY m.id {order} LIMIT ?
        """, (*params, limit))]
    directed = {row["id"]: row for row in rows if row["mention"] is not None}
    if directed:
        placeholders = ",".join("?" for _ in directed)
        for target in db.execute(f"""
            SELECT mm.message, a.id, a.name FROM message_mentions mm JOIN accounts a ON a.id=mm.account
            WHERE mm.message IN ({placeholders}) ORDER BY mm.message, mm.position
            """, tuple(directed)):
            row = directed[target["message"]]
            row.setdefault("mentions", [{"id": row["mention"], "name": row["mention_name"]}]).append(
                {"id": target["id"], "name": target["name"]})
    return rows[::-1] if descending else rows


def latest_unread_id(account):
    with database() as db:
        row = db.execute(f"""
            SELECT m.id FROM messages m JOIN chats c ON c.id=m.chat
            WHERE {INBOX_WHERE} ORDER BY m.id DESC LIMIT 1
            """, (account, account, None)).fetchone()
        return row["id"] if row else 0


def conversation_accounts(chat):
    with database() as db:
        return {row["account"] for row in db.execute("SELECT account FROM members WHERE chat=?", (chat,))}


def optional_text(args, field, maximum):
    value = args.get(field, "")
    return "" if isinstance(value, str) and not value.strip() else string(value, maximum)


def avatar_data(value):
    if value is None:
        return None
    if isinstance(value, str) and len(value) <= 90_000:
        prefix, _, encoded = value.partition(",")
        try:
            data = b64decode(encoded, validate=True)
        except (Base64Error, ValueError):
            data = b""
        if (prefix == "data:image/png;base64" and data.startswith(b"\x89PNG\r\n\x1a\n")
                or prefix == "data:image/webp;base64" and data.startswith(b"RIFF") and data[8:12] == b"WEBP"):
            return value
    raise Problem("头像格式无效或体积过大。请重新选择图片。")


def display_profiles():
    with database() as db:
        rows = db.execute("""
            SELECT a.id, COALESCE(p.display_name,'') AS display_name, p.avatar,
                   COALESCE(i.introduction,'') AS introduction
            FROM accounts a LEFT JOIN display_profiles p ON p.account=a.id
            LEFT JOIN agent_introductions i ON i.account=a.id
            WHERE p.account IS NOT NULL OR i.account IS NOT NULL
        """)
        return {row["id"]: {key: row[key] for key in ("display_name", "avatar", "introduction")} for row in rows}


def save_display_profile(args):
    account = args.get("account")
    if not isinstance(account, str) or (account != "user" and account not in AGENTS):
        raise Problem("请选择有效的账号。")
    with database(True) as db:
        if "introduction" in args:
            if account == "user":
                raise Problem("只有 Agent 支持群聊介绍。")
            introduction = optional_text(args, "introduction", 500)
            if introduction:
                db.execute("""
                    INSERT INTO agent_introductions(account,introduction) VALUES (?,?)
                    ON CONFLICT(account) DO UPDATE SET introduction=excluded.introduction
                """, (account, introduction))
            else:
                db.execute("DELETE FROM agent_introductions WHERE account=?", (account,))
        previous = db.execute("SELECT display_name,avatar FROM display_profiles WHERE account=?", (account,)).fetchone()
        name, avatar = previous if previous else ("", None)
        if "display_name" in args:
            name = optional_text(args, "display_name", 40)
        if "avatar" in args:
            avatar = avatar_data(args["avatar"])
        if name or avatar:
            db.execute("""
                INSERT INTO display_profiles(account,display_name,avatar) VALUES (?,?,?)
                ON CONFLICT(account) DO UPDATE SET display_name=excluded.display_name, avatar=excluded.avatar
            """, (account, name, avatar))
        else:
            db.execute("DELETE FROM display_profiles WHERE account=?", (account,))
    return display_profiles()


def group_contacts(account, args):
    contacts = args.get("members")
    if not isinstance(contacts, list) or not 1 <= len(contacts) <= 50:
        raise Problem("请选择 1–50 位联系人。")
    contacts = [string(contact, 40) for contact in contacts]
    if not any(contact != account for contact in contacts):
        raise Problem("请选择至少一位其他群成员。")
    return contacts


def insert_group(db, account, contacts, args, request_id=None):
    name = optional_text(args, "name", 80)
    reason = optional_text(args, "reason", 1000)
    chat = db.execute("""
        INSERT INTO chats(name,owner,reason,created_at,request_id) VALUES (?,?,?,?,?)
        """, (name, account, reason, timestamp(time.time()), request_id)).lastrowid
    add_members(db, chat, [account])
    add_members(db, chat, contacts)
    if not name:
        db.execute("UPDATE chats SET name=? WHERE id=?", (f"群聊 #{chat}", chat))
    return chat


def create_bound_group(account, args):
    origin = string(args.get("session_id"), 128)
    contacts = group_contacts(account, args)
    targets = args.get("member_sessions", {})
    if not isinstance(targets, dict):
        raise Problem("member_sessions 必须是 Agent ID 到 session ID 的映射。")
    sessions = {account: origin}
    for agent, session in targets.items():
        if agent == account or agent not in contacts or agent not in AGENTS:
            raise Problem(f"{agent} 必须是 members 中的其他 Agent。")
        if agent == "claude-desktop":
            raise Problem("Claude Desktop 只支持手动读信，无法指定接收 session。")
        require_enabled_agent(agent)
        sessions[agent] = string(session, 128)

    schemas = {agent: f"client_{index}" for index, agent in enumerate(sorted(sessions))}
    for agent in schemas:
        with closing(open_client_db(agent)):
            pass
    with database() as db:
        for agent, schema in schemas.items():
            db.execute(f"ATTACH DATABASE ? AS {schema}", (str(client_db_path(agent)),))
        db.execute("BEGIN")
        # Senders can hold a client write lock while storing a message in the central DB.
        for schema in schemas.values():
            db.execute(f"UPDATE {schema}.sessions SET active=active WHERE 0")
        db.execute("UPDATE chats SET name=name WHERE 0")

        previous = db.execute(f"SELECT chat,active,bound_at FROM {schemas[account]}.sessions WHERE session_id=?",
                              (origin,)).fetchone()
        if previous:
            chat, active, bound_at = previous
            if not active or bound_at is None:
                raise Problem("发起方 session 已被替换或尚未完成群绑定。", 409)
            for agent in targets:
                if not db.execute(f"""
                    SELECT 1 FROM {schemas[agent]}.sessions
                    WHERE chat=? AND session_id=? AND active=1 AND bound_at IS NOT NULL AND pinned=1
                    """, (chat, sessions[agent])).fetchone():
                    raise Problem(f"发起方 session 已绑定到群 {chat}，该群没有指定的 {agent} session。", 409)
            return {"id": chat, "already_bound": True}

        # Reuse a group left by the previous two-step create-and-bind implementation.
        request_id = hashlib.sha256(origin.encode("utf-8")).hexdigest()
        previous = db.execute("SELECT id FROM chats WHERE owner=? AND request_id=?", (account, request_id)).fetchone()
        if previous and targets:
            raise Problem("发起方 session 曾创建一个群。请先恢复原群绑定，或使用新的 session。", 409)
        chat = previous["id"] if previous else insert_group(db, account, contacts, args, request_id)
        for agent, schema in schemas.items():
            try:
                bind(db, chat, sessions[agent], schema=schema, pinned=agent in targets)
            except Problem as error:
                raise Problem(f"{agent}：{error}", error.status) from error
        return {"id": chat}


def dispatch(account, action, args):
    require_enabled_agent(account)
    if action == "create_bound_group":
        return create_bound_group(account, args)
    writes = {"create_group", "invite", "send_message", "ack_inbox", "move_chat"}
    with database(action in writes) as db:
        actor = db.execute("SELECT id,name,kind FROM accounts WHERE id=?", (account,)).fetchone()
        if actor is None:
            raise Problem("Bluebell 身份不存在。", 400)
        if action == "me":
            return {**dict(actor), "admin": account == "user" and actor["kind"] == "user"}
        if action == "list_enabled_agents":
            enabled = enabled_agents()
            introductions = dict(db.execute("SELECT account,introduction FROM agent_introductions"))
            return [{"id": agent, "name": name, "kind": "agent", "introduction": introductions.get(agent, "")}
                    for agent, name in AGENTS.items()
                    if agent in enabled]
        if action == "contacts":
            enabled = enabled_agents()
            return [dict(row) for row in db.execute(
                "SELECT id,name,kind FROM accounts WHERE id<>? ORDER BY kind DESC,name", (account,))
                    if row["kind"] == "user" or row["id"] in enabled]
        if action == "conversations":
            rows = db.execute("""
                SELECT c.*, u.account IS NOT NULL AS member, COALESCE(MAX(m.id),0) AS last_id
                FROM chats c LEFT JOIN members u ON u.chat=c.id AND u.account=?
                LEFT JOIN messages m ON m.chat=c.id WHERE u.account IS NOT NULL OR ?
                GROUP BY c.id ORDER BY last_id DESC,c.id DESC
                """, (account, account == "user" and actor["kind"] == "user"))
            result = []
            for row in rows:
                members = members_for(db, row["id"])
                result.append({key: row[key] for key in
                               ("id", "name", "owner", "bucket", "reason", "created_at", "last_id")}
                              | {"kind": "group", "members": members, "member": bool(row["member"])})
            return result
        if action == "create_group":
            if "member_sessions" in args:
                raise Problem("指定成员 session 时请使用带发起方 session 的建群接口。")
            request_id = string(args["request_id"], 128) if "request_id" in args else None
            if request_id is not None:
                existing = db.execute("SELECT id FROM chats WHERE owner=? AND request_id=?",
                                      (account, request_id)).fetchone()
                if existing:
                    return {"id": existing["id"]}
            return {"id": insert_group(db, account, group_contacts(account, args), args, request_id)}
        if action in {"inbox", "ack_inbox"}:
            chat = args.get("chat")
            if chat is not None:
                require_member(db, account, number(chat, 1))
            if action == "inbox":
                after = number(args["after"]) if "after" in args else None
                excluded = args.get("skip_chats", [])
                if not isinstance(excluded, list):
                    raise Problem("skip_chats 必须是群 ID 列表。")
                where = f"{INBOX_WHERE} AND (? IS NULL OR m.chat=?)"
                params = (account, account, after, chat, chat)
                if excluded:
                    where += " AND m.chat NOT IN (SELECT value FROM json_each(?))"
                    params += (json.dumps([number(chat_id, 1) for chat_id in excluded]),)
                return message_list(db, where, params, number(args.get("limit", 30), 1, 100))
            through = number(args.get("through"), 1)
            row = db.execute(f"""
                SELECT m.chat FROM messages m JOIN members u ON u.chat=m.chat
                WHERE m.id=? AND m.sender<>? AND u.account=? AND m.id>u.joined_after
                      AND {MENTION_WHERE}
                      AND (? IS NULL OR m.chat=?)
                """, (through, account, account, chat, chat)).fetchone()
            if row is None:
                raise Problem("找不到这条收件消息。", 404)
            db.execute("UPDATE members SET cursor=MAX(cursor,?) WHERE chat=? AND account=?",
                       (through, row["chat"], account))
            return {"through": through, "chat": row["chat"]}
        if action not in {"invite", "history", "send_message", "move_chat"}:
            raise Problem("操作不存在。", 404)
        chat = number(args.get("chat"), 1)
        admin = account == "user" and actor["kind"] == "user"
        if admin and action in {"history", "move_chat"}:
            room = db.execute("SELECT * FROM chats WHERE id=?", (chat,)).fetchone()
            if room is None:
                raise Problem("群聊不存在。", 404)
        else:
            room = require_member(db, account, chat)
        if action == "move_chat":
            bucket = args.get("bucket")
            if bucket not in ("active", "pending", "deleted"):
                raise Problem("群聊归档位置无效。")
            if not admin and (bucket != "pending" or room["bucket"] == "deleted"):
                raise Problem("只有管理用户可以删除或恢复群聊。", 403)
            db.execute("UPDATE chats SET bucket=? WHERE id=?", (bucket, chat))
            return {"id": chat, "bucket": bucket}
        if room["bucket"] == "deleted" and action != "history":
            raise Problem("群聊已删除。", 409)
        if action == "invite":
            if room["owner"] != account:
                raise Problem("只有群聊创建者可以邀请成员。", 403)
            add_members(db, chat, args.get("members"))
            return members_for(db, chat)
        if action == "history":
            limit = number(args.get("limit", 60), 1, 100)
            if "after" in args:
                return message_list(db, "m.chat=? AND m.id>?", (chat, number(args["after"])), limit)
            before = number(args.get("before", 2**63 - 1), 1)
            return message_list(db, "m.chat=? AND m.id<?", (chat, before), limit, descending=True)
        body = string(args.get("body"), 12000)
        mentions = []
        if "mention" in args:
            targets = args["mention"] if isinstance(args["mention"], list) else [args["mention"]]
            if not targets:
                raise Problem("请选择至少一位要 @ 的群成员。")
            mentions = list(dict.fromkeys(string(target, 40) for target in targets))
            for target in mentions:
                require_member(db, target, chat)
        request_id = string(args["request_id"], 128) if "request_id" in args else None
        if request_id is not None:
            existing = db.execute("SELECT id,chat,body,mention FROM messages WHERE sender=? AND request_id=?",
                                  (account, request_id)).fetchone()
            if existing:
                saved = {row["account"] for row in db.execute(
                    "SELECT account FROM message_mentions WHERE message=?", (existing["id"],))}
                if existing["mention"] is not None:
                    saved.add(existing["mention"])
                if (existing["chat"], existing["body"], saved) != (chat, body, set(mentions)):
                    raise Problem("此请求 ID 已用于另一条消息。", 409)
                return {"id": existing["id"]}
        now = time.time()
        if actor["kind"] == "agent":
            maximum = int(os.environ.get("BLUEBELL_AGENT_MESSAGES_PER_MINUTE", "12"))
            count = db.execute("SELECT COUNT(*) FROM messages WHERE sender=? AND sent_at>?",
                               (account, timestamp(now - 60))).fetchone()[0]
            if count >= maximum:
                raise Problem("Agent 已达到每分钟发信上限。", 429)
        message = db.execute(
            "INSERT INTO messages(chat,sender,body,sent_at,request_id,mention) VALUES (?,?,?,?,?,?)",
            (chat, account, body, timestamp(now), request_id, mentions[0] if mentions else None)).lastrowid
        db.executemany("INSERT INTO message_mentions(message,account,position) VALUES (?,?,?)",
                       ((message, target, position) for position, target in enumerate(mentions[1:], start=1)))
        return {"id": message}


