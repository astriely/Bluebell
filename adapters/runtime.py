"""Shared Bluebell client calls and session bindings."""

from contextlib import closing
from http.client import HTTPException
import json
import os
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener
from shared.client_store import bind, open_client_db as local_db
from shared.settings import DATA, ROOT, Problem, number, string
from shared.timestamps import timestamp


OPENER = build_opener(ProxyHandler({}))
BACKGROUND_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
MEMORY_LIMIT = 12000
INBOX_WAIT_DEFAULT = 15
INBOX_WAIT_MAX = 60


def group_mcp(account, chat, port=None, session=None):
    env = {"BLUEBELL_AGENT": account, "BLUEBELL_CHAT_ID": str(chat),
           "BLUEBELL_PORT": str(port or os.environ.get("BLUEBELL_PORT", "8765")),
           "BLUEBELL_DATA": str(DATA.resolve())}
    if session:
        env["BLUEBELL_SESSION_ID"] = session
    return {"command": sys.executable, "args": ["-X", "utf8", str(ROOT / "adapters"), "mcp"], "env": env}


def message_input(message):
    return json.dumps({"tool": "bluebell", "source": message.get("sender", message.get("sender_name")),
                       "content": message["body"]}, ensure_ascii=False)


def api_url(action):
    port = int(os.environ.get("BLUEBELL_PORT", "8765"))
    return f"http://127.0.0.1:{port}/api/{action}"


def request(account, action, args):
    req = Request(api_url(action), json.dumps(args).encode(), {
        "X-Bluebell-Actor": account, "Content-Type": "application/json",
    })
    timeout = 20 if action == "create_bound_group" else 5
    if action == "wait_inbox":
        timeout += number(args.get("timeout", INBOX_WAIT_DEFAULT), 0, INBOX_WAIT_MAX)
    try:
        with OPENER.open(req, timeout=timeout) as response:
            return json.load(response)
    except HTTPError as error:
        with error:
            try:
                detail = json.load(error)["error"]
            except (KeyError, TypeError, ValueError, OSError, HTTPException):
                detail = f"Bluebell 请求失败（HTTP {error.code}）。"
            raise Problem(detail, error.code) from error
    except (URLError, OSError, HTTPException) as error:
        raise Problem("无法连接 Bluebell。请由用户启动主程序。", 503) from error


def inbox_events(account, stop, session=None):
    url = api_url("events")
    if session:
        url += "?" + urlencode({"session": session})
    req = Request(url, headers={"Accept": "text/event-stream", "X-Bluebell-Actor": account})
    while not stop.is_set():
        try:
            with OPENER.open(req, timeout=20) as stream:
                for line in stream:
                    if stop.is_set():
                        return
                    if line == b"event: change\n":
                        yield
        except HTTPError as error:
            with error:
                if error.code == 403:
                    return
                raise
        except (URLError, OSError):
            # Reconnect the event stream when the Bluebell service restarts.
            pass
        stop.wait(1)


def bound_chat(account, session_id):
    with closing(local_db(account)) as db:
        row = db.execute("SELECT chat,active,bound_at FROM sessions WHERE session_id=?", (session_id,)).fetchone()
    if row and not row[1]:
        raise Problem("该客户端会话已被替换。", 409)
    return row[0] if row and row[2] is not None else None


def active_session(db, chat):
    row = db.execute("SELECT session_id FROM sessions WHERE chat=? AND active=1 AND bound_at IS NOT NULL",
                     (chat,)).fetchone()
    return row[0] if row else None


def create_bound_group(account, session_id, args):
    return request(account, "create_bound_group", {**args, "session_id": session_id})


def send_bound_message(account, session_id, args, dispatch=request):
    if not session_id:
        raise Problem("无法识别当前客户端会话。", 409)
    session_id = string(session_id, 128)
    chat = number(args["chat"], 1) if "chat" in args else None
    with closing(local_db(account)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT chat FROM sessions WHERE session_id=? AND active=1 AND bound_at IS NOT NULL",
                         (session_id,)).fetchone()
        if not row or (chat is not None and row[0] != chat):
            raise Problem("当前 Agent 需要先为这个群创建或绑定客户端会话。", 409)
        return dispatch(account, "send_message", {**args, "chat": row[0]})


def group_memory(account, action, args, session=None):
    """Keep an agent's explicit handoff note in its own local database."""
    chat = number(args.get("chat"), 1)
    rooms = request(account, "conversations", {})
    room = next((room for room in rooms if room["id"] == chat and room["member"]), None)
    if room is None:
        raise Problem("会话不存在或当前账号无权访问。", 404)
    with closing(local_db(account)) as db, db:
        db.execute("BEGIN IMMEDIATE" if action == "save_memory" else "BEGIN")
        if session and not db.execute(
            "SELECT 1 FROM sessions WHERE chat=? AND session_id=? AND active=1 AND bound_at IS NOT NULL",
            (chat, session),
        ).fetchone():
            raise Problem("当前客户端会话没有绑定到这个群，或已被替换。", 409)
        if action == "get_memory":
            row = db.execute("SELECT note,note_at FROM sessions WHERE chat=? AND active=1", (chat,)).fetchone()
            return {"chat": chat, "note": row[0] if row else None, "updated_at": row[1] if row else None}
        if room["bucket"] == "deleted":
            raise Problem("群聊已删除。", 409)
        note = string(args.get("note"), MEMORY_LIMIT)
        updated_at = timestamp(time.time())
        db.execute("""
            INSERT INTO sessions (chat,note,note_at) VALUES (?,?,?)
            ON CONFLICT(chat) WHERE active=1 DO UPDATE SET note=excluded.note, note_at=excluded.note_at
            """, (chat, note, updated_at))
        return {"chat": chat, "updated_at": updated_at}


def config_for(account):
    try:
        text = (DATA / "clients.json").read_text(encoding="utf-8")
    except FileNotFoundError:
        text = (ROOT / "adapters" / "clients.json").read_text(encoding="utf-8")
    return json.loads(text)[account]


def launch(config):
    command = config.get("launch")
    if not command:
        raise Problem("该客户端的启动命令尚未配置。")
    subprocess.Popen(command)
