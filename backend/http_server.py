"""Loopback web console and JSON API."""

from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
import sqlite3
from threading import Thread
import time
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from adapters.antigravity import watch as watch_antigravity
from adapters.claude_code.wake import watch as watch_claude
from adapters.codex.inbox import watch as watch_codex
from adapters.dsh import inbox as dsh_inbox
from adapters.dsh.wake import watch as watch_dsh
from adapters.runtime import INBOX_WAIT_DEFAULT, INBOX_WAIT_MAX, send_bound_message
from shared.settings import (
    AGENTS, FRONTEND_DIST, Problem, enabled_agents, number, require_enabled_agent, set_agent_enabled, string,
)

from .agent_detection import detect_agents
from .agent_runtime import agent_request, start_model_catalogs
from .changes import ChangeFeed
from .store import conversation_accounts, dispatch, display_profiles, latest_unread_id, save_display_profile


ASSET_MIME = {".html": "text/html", ".js": "text/javascript", ".css": "text/css"}
GROUP_CREATION = {"create_group", "create_bound_group"}
CONVERSATION_CHANGES = GROUP_CREATION | {"invite", "send_message", "move_chat"}
CHANGE_EVENT = b"event: change\ndata: {}\n\n"
KEEPALIVE = b": keepalive\n\n"


class Handler(BaseHTTPRequestHandler):
    def reply(self, status, content, mime):
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(content)

    def reply_json(self, status, result):
        self.reply(status, json.dumps(result, ensure_ascii=False).encode("utf-8"), "application/json")

    def check_host(self):
        if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
            raise Problem("请通过 127.0.0.1 打开 Bluebell。", 403)

    def actor(self):
        origin = self.headers.get("Origin")
        if origin and origin != f"http://127.0.0.1:{self.server.server_port}":
            raise Problem("请求来源无效。", 403)
        return self.headers.get("X-Bluebell-Actor", "user")

    def stream_changes(self, session):
        account = self.actor()
        if account != "user" and account not in AGENTS:
            raise Problem("Bluebell 身份不存在。")
        feed = self.server.changes
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        with feed.subscribe(account, session, self.connection) as version:
            try:
                enabled = account == "user" or account in enabled_agents()
                self.wfile.write(CHANGE_EVENT if enabled else KEEPALIVE)
                self.wfile.flush()
                while True:
                    updated = feed.wait(account, version, timeout=15)
                    if updated is None:
                        return
                    enabled = account == "user" or account in enabled_agents()
                    self.wfile.write(CHANGE_EVENT if enabled and updated != version else KEEPALIVE)
                    self.wfile.flush()
                    version = updated
            except (OSError, Problem):
                return

    def do_GET(self):
        try:
            self.check_host()
            url = urlsplit(self.path)
            path = url.path
            if path == "/api/events":
                self.stream_changes(parse_qs(url.query).get("session", [None])[0])
                return
            if path == "/":
                asset = FRONTEND_DIST / "index.html"
                if not asset.is_file():
                    self.reply(503, "请先运行 npm --prefix frontend run build 构建 Bluebell 控制台。".encode(),
                               "text/plain")
                    return
            elif path.startswith("/assets/") and path.count("/") == 2:
                asset = FRONTEND_DIST / path.lstrip("/")
            else:
                raise Problem("页面不存在。", 404)
            if not asset.is_file():
                raise Problem("页面不存在。", 404)
            mime = ASSET_MIME.get(asset.suffix) or mimetypes.guess_type(asset)[0] or "application/octet-stream"
            self.reply(200, asset.read_bytes(), mime)
        except Problem as error:
            self.reply_json(error.status, {"error": str(error)})

    def do_POST(self):
        try:
            self.check_host()
            path = urlsplit(self.path).path
            if not path.startswith("/api/"):
                raise Problem("接口不存在。", 404)
            account = self.actor()
            action = path.removeprefix("/api/")
            if action in {"service_status", "service_stop"}:
                self.service_control(action)
                return
            if self.headers.get_content_type() != "application/json":
                raise Problem("请求须使用 JSON。", 415)
            length = int(self.headers.get("Content-Length", 0))
            if not 0 < length <= 100_000:
                raise Problem("请求大小无效。", 413)
            args = json.loads(self.rfile.read(length))
            if not isinstance(args, dict):
                raise Problem("请求须为 JSON 对象。")
            self.reply_json(200, self.dispatch_request(account, action, args))
        except Problem as error:
            self.reply_json(error.status, {"error": str(error)})
        except (ValueError, UnicodeError):
            self.reply_json(400, {"error": "请求数据无效。"})
        except sqlite3.Error as error:
            self.log_error("SQLite: %s", error)
            self.reply_json(503, {"error": "Bluebell 暂时无法访问数据库，请重试。"})

    def service_control(self, action):
        token = self.server.service_token
        supplied = self.headers.get("X-Bluebell-Service-Token", "")
        if not token or not compare_digest(token.encode("ascii"), supplied.encode("utf-8")):
            raise Problem("接口不存在。", 404)
        self.reply_json(200, {"pid": os.getpid()})
        if action == "service_stop":
            self.server.shutdown()

    def dispatch_request(self, account, action, args):
        if action == "wait_inbox":
            deadline = time.monotonic() + number(args.get("timeout", INBOX_WAIT_DEFAULT), 0, INBOX_WAIT_MAX)
            feed = self.server.changes
            version = feed.version(account)
            while version is not None:
                messages = dispatch(account, "inbox", args)
                remaining = deadline - time.monotonic()
                if messages or remaining <= 0:
                    return messages
                version = feed.wait(account, version, timeout=remaining)
            return []
        if action in {"display_profiles", "save_display_profile"}:
            if account != "user":
                raise Problem("只有管理用户可以查看或修改网页资料。", 403)
            return save_display_profile(args) if action == "save_display_profile" else display_profiles()
        if action in {"agent_runtime", "set_agent_runtime", "agent_models", "open_agent_session", "open_agent_client"}:
            if account != "user":
                raise Problem("只有管理用户可以操作 Agent 设置和客户端。", 403)
            result = agent_request(action, args, self.server.model_catalogs)
            if action == "agent_models" and args["agent"] == "dsh":
                return self.server.dsh_models
            if action == "open_agent_session" and args["agent"] == "dsh":
                self.server.dsh_focus = (time.monotonic() + 25,
                                         {**result, "request_id": str(uuid4())})
            if action == "set_agent_runtime" and "chat" in args:
                self.server.changes.publish({account, args["agent"]})
            return result
        if action in {"agent_settings", "set_agent_enabled"}:
            if account != "user":
                raise Problem("只有管理用户可以查看或修改 Agent 设置。", 403)
            if action == "set_agent_enabled":
                agent = args.get("agent")
                if set_agent_enabled(agent, args.get("enabled")):
                    self.server.changes.publish({account, agent})
            elif args.get("rescan") is True:
                self.server.installed_agents = detect_agents()
            enabled = enabled_agents()
            installed = self.server.installed_agents
            return [{"id": agent, "name": name, "enabled": agent in enabled, "installed": agent in installed}
                    for agent, name in AGENTS.items()]
        if action in {"send_session_message", "dsh_delivery", "dsh_bind", "dsh_models", "dsh_session_focus"}:
            if account != "dsh":
                raise Problem("此接口用于 dsh 适配器。", 403)
            require_enabled_agent(account)
            if action == "dsh_session_focus":
                expires, focus = self.server.dsh_focus
                return focus if expires > time.monotonic() else None
            if action == "dsh_models":
                models = args.get("models")
                if not isinstance(models, list) or not all(isinstance(item, dict) for item in models):
                    raise Problem("dsh 模型目录格式无效。")
                self.server.dsh_models = models
                return {}
            if action == "dsh_delivery":
                return dsh_inbox.next_delivery(dispatch, args.get("skip_chats", []))
            if action == "dsh_bind":
                return dsh_inbox.record_session(dispatch, args)
            session = string(args.pop("session_id", None), 128)
            if args.keys() - {"body", "request_id", "mention"}:
                raise Problem("会话发信仅接受正文、请求 ID 和 @ 对象。")
            return send_bound_message(account, session, args, self.dispatch_request)

        result = dispatch(account, action, args)
        if action == "conversations" and account == "user":
            issues = self.server.changes.delivery_issues()
            enabled = enabled_agents()
            for room in result:
                room["delivery_errors"] = [{"account": agent, "message": message}
                                           for (agent, chat), message in sorted(issues.items())
                                           if chat == room["id"] and agent in enabled]
        if action in CONVERSATION_CHANGES:
            chat = result["id"] if action in GROUP_CREATION else args["chat"]
            self.server.changes.publish(conversation_accounts(chat) | {"user"})
        if action == "ack_inbox":
            self.server.changes.publish({account})
        return result

def serve(port, *, service_token=None, on_ready=None):
    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        server.changes = ChangeFeed()
        server.service_token = service_token
        server.installed_agents = detect_agents()
        server.model_catalogs = start_model_catalogs(server.installed_agents)
        server.dsh_models = []
        server.dsh_focus = (0, None)
        if on_ready is not None:
            on_ready(server.server_port)
        desktop_workers = [
            Thread(target=watch, args=(lambda account=account: latest_unread_id(account), server.changes), daemon=True)
            for account, watch in (("dsh", watch_dsh), ("antigravity", watch_antigravity))
        ]
        codex_workers = [Thread(target=watch_codex, args=(server.changes, dispatch, account, server.server_port),
                                daemon=True) for account in ("codex", "codex-vscode")]
        for worker in (*desktop_workers, *codex_workers):
            worker.start()
        Thread(target=watch_claude, args=(server.changes, dispatch, server.server_port), daemon=True).start()
        print(f"打开 Bluebell 控制台 · http://127.0.0.1:{server.server_port}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.changes.close()
            deadline = time.monotonic() + 6
            for worker in (*desktop_workers, *codex_workers):
                worker.join(timeout=max(0, deadline - time.monotonic()))
