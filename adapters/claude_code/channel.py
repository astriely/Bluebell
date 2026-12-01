"""Opt-in Claude Code MCP channel. Each process delivers to one bound group."""

from contextlib import closing
import json
import os
import sys
from threading import Event, Lock, Thread

from shared.settings import Problem

from ..mcp_server import response
from ..runtime import active_session, inbox_events, local_db, request


def run(chat, session):
    write_lock = Lock()
    stop = Event()

    def write(message):
        with write_lock:
            sys.stdout.buffer.write((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))
            sys.stdout.buffer.flush()

    def send(message):
        write({
            "jsonrpc": "2.0",
            "method": "notifications/claude/channel",
            "params": {
                "content": message["body"],
                "meta": {"tool": "bluebell", "message_id": str(message["id"]),
                         "source": message["sender"]},
            },
        })

    def follow_inbox():
        last_sent = None
        with closing(local_db("claude-code")) as db:
            for _ in inbox_events("claude-code", stop, session):
                try:
                    with db:
                        db.execute("BEGIN IMMEDIATE")
                        if active_session(db, chat) == session:
                            pending = request("claude-code", "inbox", {"chat": chat, "limit": 1})
                            if pending and pending[0]["id"] != last_sent:
                                send(pending[0])
                                last_sent = pending[0]["id"]
                except Problem as error:
                    if error.status != 403:
                        raise

    worker = None
    try:
        for line in sys.stdin.buffer:
            result = response(line, "claude-code", channel=True)
            if result is not None:
                write(result)
                continue
            try:
                notification = json.loads(line)
            except ValueError:
                continue
            if (worker is None and isinstance(notification, dict)
                    and notification.get("method") == "notifications/initialized"):
                worker = Thread(target=follow_inbox, daemon=True)
                worker.start()
    finally:
        stop.set()


def main():
    try:
        chat_id = int(os.environ["BLUEBELL_CHAT_ID"])
        session_id = os.environ.get("BLUEBELL_SESSION_ID") or os.environ["CLAUDE_CODE_SESSION_ID"]
    except (KeyError, ValueError) as error:
        sys.exit(f"Bluebell Claude Channel: {error}")
    run(chat_id, session_id)
