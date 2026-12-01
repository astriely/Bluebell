"""Bridge Bluebell to a bound Claude Code VS Code stream-json session."""

from contextlib import closing
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
from threading import Event, Lock, Thread
from uuid import NAMESPACE_URL, UUID, uuid5

from shared.settings import ROOT, Problem

from ..runtime import inbox_events, local_db, request


ACCOUNT = "claude-code"
LOG = logging.getLogger(__name__)
ECHO_TIMEOUT = 20


def option(args, name):
    for i, arg in enumerate(args):
        if arg == name and i + 1 < len(args):
            return args[i + 1]
        if arg.startswith(name + "="):
            return arg.split("=", 1)[1]
    return None


def session_uuid(value):
    try:
        return str(UUID(value)) if isinstance(value, str) else None
    except ValueError:
        return None


class Bridge:
    def __init__(self, child, session):
        self.child = child
        self.session = session
        self.stop = Event()
        self.ready = Event()
        self.write_lock = Lock()
        self.confirmed = Event()
        self.delivery_id = None

    def write(self, line):
        with self.write_lock:
            self.child.stdin.write(line)
            self.child.stdin.flush()

    def forward_input(self):
        pending = b""
        try:
            while chunk := os.read(sys.stdin.fileno(), 8192):
                pending += chunk
                boundary = pending.rfind(b"\n") + 1
                if boundary:
                    self.write(pending[:boundary])
                    pending = pending[boundary:]
                    if self.session:
                        self.ready.set()
            if pending:
                self.write(pending + b"\n")
        except OSError:
            pass
        finally:
            self.close()
            with self.write_lock:
                self.child.stdin.close()

    def close(self):
        self.stop.set()
        self.ready.set()
        self.confirmed.set()

    def observe(self, line):
        try:
            event = json.loads(line)
        except ValueError:
            return
        if not isinstance(event, dict):
            return
        if event.get("type") == "system" and event.get("subtype") == "init":
            self.session = session_uuid(event.get("session_id")) or self.session
            if self.session:
                self.ready.set()
        if self.delivery_id and event.get("type") == "user" and event.get("uuid") == self.delivery_id:
            self.confirmed.set()

    def deliver(self, chat, session, message):
        message_id = message["id"]
        key = f"bluebell:{session}:{message_id}:{message['sent_at']}"
        delivery_id = str(uuid5(NAMESPACE_URL, key))
        if self.delivery_id != delivery_id:
            self.confirmed.clear()
            self.delivery_id = delivery_id
            text = json.dumps({"tool": "bluebell", "source": message["sender"], "content": message["body"]},
                              ensure_ascii=False)
            event = {"type": "user", "session_id": session, "uuid": delivery_id,
                     "parent_tool_use_id": None, "message": {"role": "user", "content": text}}
            self.write((json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8"))
        if not self.confirmed.wait(ECHO_TIMEOUT):
            raise Problem(f"Claude Code 尚未回显群 {chat} 的消息 {message_id}。", 503)
        if not self.stop.is_set():
            request(ACCOUNT, "ack_inbox", {"chat": chat, "through": message_id})

    def follow_inbox(self):
        self.ready.wait()
        if self.stop.is_set():
            return
        with closing(local_db(ACCOUNT)) as db:
            previous_error = None
            while not self.stop.is_set():
                try:
                    with closing(inbox_events(ACCOUNT, self.stop, self.session)) as events:
                        for _ in events:
                            self.drain_inbox(db)
                            previous_error = None
                    return
                except (Problem, OSError) as error:
                    if self.stop.is_set():
                        return
                    if str(error) != previous_error:
                        LOG.warning("Bluebell Claude Code：%s", error)
                        previous_error = str(error)
                    self.stop.wait(5)

    def drain_inbox(self, db):
        while not self.stop.is_set():
            session = self.session
            row = db.execute("""
                SELECT chat FROM sessions WHERE session_id=? AND active=1 AND bound_at IS NOT NULL
            """, (session,)).fetchone()
            if not row:
                return
            chat, = row
            pending = request(ACCOUNT, "inbox", {"chat": chat, "limit": 1})
            if not pending:
                return
            self.deliver(chat, session, pending[0])

    def run(self):
        Thread(target=self.forward_input, daemon=True).start()
        Thread(target=self.follow_inbox, daemon=True).start()
        try:
            for line in self.child.stdout:
                self.observe(line)
                sys.stdout.buffer.write(line)
                sys.stdout.buffer.flush()
            return self.child.wait()
        finally:
            self.close()


def main(command, args):
    if (os.environ.get("CLAUDE_CODE_ENTRYPOINT") != "claude-vscode"
            or option(args, "--input-format") != "stream-json"
            or not Path.cwd().resolve().is_relative_to(ROOT)):
        return subprocess.call([command, *args])
    session = session_uuid(option(args, "--resume") or option(args, "--session-id"))
    if "--replay-user-messages" not in args:
        args.append("--replay-user-messages")
    env = {**os.environ, "BLUEBELL_CLAUDE_VSCODE_INBOX": "1"}
    with subprocess.Popen([command, *args], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        return Bridge(child, session).run()
