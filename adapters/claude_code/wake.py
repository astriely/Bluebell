"""Deliver to a connected Claude Code bridge or run its native session."""

from contextlib import closing
import logging
import os
import shutil
import sqlite3
import subprocess
from urllib.parse import urlencode
from uuid import uuid4

from shared.settings import ROOT, Problem, enabled_agents
from backend.store import agent_settings

from ..runtime import BACKGROUND_FLAGS, active_session, bind, config_for, local_db
from . import client


ACCOUNT = "claude-code"
LOG = logging.getLogger(__name__)
DELIVERY_ERRORS = (Problem, OSError, ValueError, sqlite3.Error, subprocess.SubprocessError)


def open_session(session):
    code = shutil.which("code.cmd" if os.name == "nt" else "code")
    if not code:
        raise Problem("找不到 VS Code 的 code 命令。")
    subprocess.run([code, "--folder-uri", ROOT.as_uri()], check=True, creationflags=BACKGROUND_FLAGS)
    uri = "vscode://Anthropic.claude-code/open?" + urlencode({"session": session})
    subprocess.run([code, "--open-url", uri], check=True, creationflags=BACKGROUND_FLAGS)


def wake_pending(changes, dispatch, handled, config, port, *, failures=None):
    rooms = dispatch(ACCOUNT, "conversations", {})
    with closing(local_db(ACCOUNT)) as db:
        for room in rooms:
            chat = room["id"]
            if room["bucket"] == "deleted" or (failures is not None and chat in failures):
                continue
            try:
                if wake_room(changes, dispatch, handled, config, port, db, chat):
                    return True
            except DELIVERY_ERRORS as error:
                if failures is None or (isinstance(error, Problem) and error.status == 403):
                    raise
                failures[chat] = str(error)
    return False


def wake_room(changes, dispatch, handled, config, port, db, chat):
    pending = dispatch(ACCOUNT, "inbox", {"chat": chat, "limit": 1})
    if not pending:
        return False
    session = active_session(db, chat)
    message = pending[0]
    if session and changes.connected(ACCOUNT, session):
        return False
    if session and config.get("delivery") == "vscode":
        if message["id"] != handled.get(chat):
            open_session(session)
            handled[chat] = message["id"]
        return False
    with db:
        db.execute("BEGIN IMMEDIATE")
        session = active_session(db, chat)
        created = session is None
        if created:
            session = str(uuid4())
            bind(db, chat, session)
            db.execute("UPDATE sessions SET managed=1 WHERE session_id=?", (session,))
        managed, = db.execute("SELECT managed FROM sessions WHERE session_id=?", (session,)).fetchone()
    # The native turn may use its group MCP tools, which also read the binding.
    settings = agent_settings(ACCOUNT, chat) or {}
    selected = config | {"default_" + key: value for key, value in settings.items() if value}
    client.submit(selected, chat, session, message, port=port, create=created, managed=bool(managed))
    dispatch(ACCOUNT, "ack_inbox", {"chat": chat, "through": message["id"]})
    return True


def watch(changes, dispatch, port=None):
    try:
        config = config_for(ACCOUNT)
    except (OSError, ValueError, KeyError):
        return
    if not config.get("auto_launch", True):
        return
    handled = {}
    version = changes.version(ACCOUNT)
    previous_error = None
    while version is not None:
        retry = None
        try:
            failures = {}
            if ACCOUNT in enabled_agents():
                while wake_pending(changes, dispatch, handled, config, port, failures=failures):
                    if changes.version(ACCOUNT) is None:
                        return
            detail = "\n".join(f"群 {chat}：{message}" for chat, message in sorted(failures.items()))
        except DELIVERY_ERRORS as error:
            detail = str(error)
        if detail:
            if detail != previous_error:
                LOG.warning("Bluebell 暂未能投递到 Claude Code：%s", detail)
            retry = 5
        previous_error = detail
        version = changes.wait(ACCOUNT, version, timeout=retry)
