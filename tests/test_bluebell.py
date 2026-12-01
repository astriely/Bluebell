"""Integration coverage for the group and private chat acceptance scenario."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import socket
from pathlib import Path
from contextlib import closing
import subprocess
from queue import Queue
from threading import Event, Thread
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from adapters import antigravity, runtime
from adapters.claude_code import wake as claude_wake
from adapters.claude_code import vscode as claude_vscode
from adapters.codex import client as codex_client
from adapters.codex import desktop as codex_desktop
from adapters.codex import inbox as codex_inbox
from adapters.host import identify_host
from backend import agent_detection, agent_runtime, store
from backend.changes import ChangeFeed
from shared import client_store, settings
from shared.settings import AGENTS, FRONTEND_DIST, ROOT, Problem


class BluebellIntegrationTest(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(store, "DATA", Path(temporary)))
        self.enterContext(patch.object(settings, "DATA", Path(temporary)))
        self.env = {**os.environ, "BLUEBELL_DATA": temporary, "PYTHONUTF8": "1",
                    "BLUEBELL_AGENT_MESSAGES_PER_MINUTE": "1"}
        self.env.pop("BLUEBELL_CHAT_ID", None)
        self.env.pop("BLUEBELL_SESSION_ID", None)
        self.env.pop("CODEX_THREAD_ID", None)
        self.env.pop("CLAUDE_CODE_SESSION_ID", None)
        self.env.pop("BLUEBELL_AGENT", None)
        self.agent_config = Path(temporary) / "agents.json"
        self.client_config = Path(temporary) / "clients.json"
        self.client_config.write_text(json.dumps({
            agent: {"auto_launch": False} for agent in ("dsh", "antigravity")
        }), encoding="utf-8")
        store.initialize()
        self.base = self.start_web()
        self.env["BLUEBELL_PORT"] = self.base.rsplit(":", 1)[1]
        self.local = build_opener(ProxyHandler({}))

    def mcp(self, account, *requests, legacy=False):
        lines = [
            json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params})
            for i, (method, params) in enumerate(requests)
        ]
        command = [sys.executable, str(ROOT / "mcp_server.py")] if legacy else [sys.executable, str(ROOT / "adapters"), "mcp"]
        env = self.env.copy()
        if account:
            env["BLUEBELL_AGENT"] = account
        process = subprocess.run(command, cwd=self.env["BLUEBELL_DATA"],
                                 input="\n".join(lines) + "\n", text=True, encoding="utf-8",
                                 capture_output=True, check=True, timeout=10, env=env)
        return [json.loads(line)["result"] for line in process.stdout.splitlines()]

    def call(self, account, action, **args):
        result, = self.mcp(account, ("tools/call", {"name": action, "arguments": args}))
        if result.get("isError"):
            return result
        text = result["content"][0]["text"]
        return text if action == "history" else json.loads(text)

    def start_web(self):
        server = subprocess.Popen([sys.executable, str(ROOT / "service.py"), "serve", "--port", "0"],
                                  cwd=ROOT, env=self.env, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True, encoding="utf-8")

        def stop():
            server.terminate()
            server.wait(timeout=5)
            server.stdout.close()

        self.addCleanup(stop)
        line = server.stdout.readline()
        self.assertIn("http://", line)
        address = urlsplit("http://" + line.split("http://", 1)[1].strip())
        return f"http://{address.netloc}"

    def post(self, account, action, /, **args):
        request = Request(self.base + "/api/" + action, json.dumps(args).encode(),
                          {"X-Bluebell-Actor": account,
                           "Content-Type": "application/json"})
        with self.local.open(request, timeout=3) as response:
            return json.load(response)

    def test_host_detection_and_enabled_agents(self):
        processes = {
            5: (4, "python.exe"),
            4: (3, "DeepSeek Harness.exe"),
            3: (2, "codex.exe"),
        }
        self.assertEqual(identify_host(processes, 5), "dsh")
        self.assertEqual(identify_host({1: (0, "claude.exe")}, 1), "claude-code")
        self.assertEqual(identify_host({1: (0, "Claude.exe")}, 1), "claude-desktop")

        chat = self.post("user", "create_group", members=["claude-code"])["id"]
        self.agent_config.write_text('{"enabled_agents":["codex","dsh"]}', encoding="utf-8")
        self.env["BLUEBELL_AGENT"] = "dsh"
        init, identity = self.mcp(None, ("initialize", {}), ("tools/call", {"name": "me"}))
        self.assertIn("list_enabled_agents", init["instructions"])
        self.assertNotIn("claude-code", init["instructions"])
        self.assertEqual(json.loads(identity["content"][0]["text"])["id"], "dsh")
        self.assertEqual({contact["id"] for contact in self.post("user", "contacts")}, {"codex", "dsh"})
        self.assertIn("claude-code", [member["id"] for member in self.post("user", "conversations")[0]["members"]])
        for actor, action, args in [
            ("claude-code", "inbox", {}),
            ("user", "create_group", {"members": ["claude-code"]}),
            ("user", "invite", {"chat": chat, "members": ["claude-desktop"]}),
        ]:
            with self.assertRaises(HTTPError) as denied:
                self.post(actor, action, **args)
            with denied.exception as error:
                self.assertEqual(error.code, 403)

    def test_installed_mcp_entry_point_from_another_directory(self):
        for account in ("claude-code", "codex", "codex-vscode"):
            with self.subTest(account=account):
                init, identity, agents = self.mcp(
                    account,
                    ("initialize", {}),
                    ("tools/call", {"name": "me"}),
                    ("tools/call", {"name": "list_enabled_agents"}),
                    legacy=True,
                )
                self.assertEqual(init["serverInfo"]["name"], "Bluebell")
                self.assertEqual(json.loads(identity["content"][0]["text"])["id"], account)
                self.assertIn("codex", {agent["id"] for agent in json.loads(agents["content"][0]["text"])})

    def test_claude_wait_finds_reply_from_background_codex_delivery(self):
        temporary = Path(self.env["BLUEBELL_DATA"])
        claude_cli_started = temporary / "claude-cli-started"
        # Emulate the Codex App Server, including a reply through the MCP configuration of its new thread.
        codex = r'''
import ctypes
import json
import os
import subprocess
import sys
from threading import Thread

if os.name == "nt":
    assert not ctypes.windll.kernel32.GetConsoleWindow()
session = "00000000-0000-4000-8000-000000000318"
mcp = None

def reply():
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "send_message", "arguments": {"body": "native reply", "mention": "claude-code"},
        "_meta": {"threadId": session},
    }}
    result = subprocess.run([mcp["command"], *mcp["args"]], env={**os.environ, **mcp["env"]},
                            input=json.dumps(request) + "\n", text=True, capture_output=True, check=True)
    assert not json.loads(result.stdout)["result"].get("isError"), result.stdout

for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    method = request["method"]
    if method == "thread/start":
        mcp = request["params"]["config"]["mcp_servers.bluebell"]
    result = {"thread": {"id": session, "status": {"type": "idle"}}}
    if method == "turn/start":
        assert json.loads(request["params"]["input"][0]["text"])["source"] == "claude-code"
        result = {"turn": {"id": "native-turn"}}
    print(json.dumps({"id": request["id"], "result": result}), flush=True)
    if method == "turn/start":
        Thread(target=reply, daemon=True).start()
'''
        self.client_config.write_text(json.dumps({
            "codex": {"cli": [sys.executable, "-u", "-c", codex]},
            "claude-code": {"cli": [sys.executable, "-c",
                                    "from pathlib import Path; import sys; Path(sys.argv[1]).touch()",
                                    str(claude_cli_started)]},
        }), encoding="utf-8")
        self.base = self.start_web()
        self.env["BLUEBELL_PORT"] = self.base.rsplit(":", 1)[1]
        self.env["CLAUDE_CODE_SESSION_ID"] = "00000000-0000-4000-8000-000000000319"
        command = [sys.executable, str(ROOT / "mcp_server.py")]
        with subprocess.Popen(command, env={**self.env, "BLUEBELL_AGENT": "claude-code"},
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8") as mcp:
            responses = Queue()

            def read_responses():
                for line in mcp.stdout:
                    responses.put(line)

            Thread(target=read_responses, daemon=True).start()

            def call(name, **args):
                mcp.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                    "name": name, "arguments": args,
                }}) + "\n")
                mcp.stdin.flush()
                result = json.loads(responses.get(timeout=10))["result"]
                self.assertFalse(result.get("isError"), result)
                return json.loads(result["content"][0]["text"])

            try:
                chat = call("create_group", members=["codex"])["id"]
                sent = call("send_message", body="Please reply", mention="codex")["id"]
                reply, = call("wait_inbox", after=sent, timeout=8)
                self.assertEqual((reply["sender"], reply["body"]), ("codex", "native reply"))
                self.assertEqual(self.post("codex", "inbox", chat=chat), [])
                self.assertEqual(call("inbox")[0]["id"], reply["id"])
                call("ack_inbox", through=reply["id"])
                self.assertEqual(call("wait_inbox", timeout=0), [])
                self.assertEqual(call("wait_inbox", after=sent, timeout=0), [reply])
                self.assertFalse(claude_cli_started.exists())
            finally:
                mcp.stdin.close()
                mcp.wait(timeout=5)

    def test_codex_vscode_identity_and_bound_mcp_session(self):
        processes = {3: (2, "codex.exe"), 2: (1, "Code.exe")}
        self.assertEqual(identify_host(processes, 3), "codex-vscode")
        self.assertEqual(identify_host({3: (2, "codex.exe"), 2: (1, "Codex Desktop.exe")}, 3), "codex")
        init, = self.mcp("codex-vscode", ("initialize", {}))
        self.assertIn("call send_message in the bound group", init["instructions"])
        self.assertIn("codex-vscode", {agent["id"] for agent in self.call("codex-vscode", "list_enabled_agents")})
        self.assertIn("codex-vscode", {contact["id"] for contact in self.post("user", "contacts")})
        metadata = {"threadId": "vscode-session"}
        created, sent = self.mcp(
            "codex-vscode",
            ("tools/call", {"name": "create_group", "arguments": {"members": ["user"]}, "_meta": metadata}),
            ("tools/call", {"name": "send_message", "arguments": {"body": "From VS Code"}, "_meta": metadata}),
        )
        self.assertFalse(sent.get("isError"))
        chat = json.loads(created["content"][0]["text"])["id"]
        self.assertEqual(self.post("user", "history", chat=chat)[0]["sender"], "codex-vscode")
        reply = self.post("user", "send_message", chat=chat, body="Reply", mention="codex-vscode")
        self.assertEqual(self.call("codex-vscode", "inbox")[0]["id"], reply["id"])

    def test_agent_settings_update_an_existing_mcp_connection_and_event_stream(self):
        settings = self.post("user", "agent_settings", rescan=True)
        self.assertEqual({agent["id"] for agent in settings}, set(AGENTS))
        self.assertTrue(all(type(agent["installed"]) is bool and agent["enabled"] for agent in settings))
        for actor, agent, enabled, status in (
            ("dsh", "codex-vscode", False, 403),
            ("user", "unknown", False, 400),
            ("user", "codex-vscode", "false", 400),
        ):
            with self.assertRaises(HTTPError) as rejected:
                self.post(actor, "set_agent_enabled", agent=agent, enabled=enabled)
            with rejected.exception as error:
                self.assertEqual(error.code, status)

        self.post("user", "set_agent_enabled", agent="dsh", enabled=False)
        command = [sys.executable, str(ROOT / "adapters"), "mcp"]
        env = {**self.env, "BLUEBELL_AGENT": "dsh"}
        with subprocess.Popen(command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              text=True, encoding="utf-8") as process:
            replies = Queue()

            def read_replies():
                for line in process.stdout:
                    replies.put(json.loads(line)["result"])

            Thread(target=read_replies, daemon=True).start()

            def exchange(method, params):
                process.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}) + "\n")
                process.stdin.flush()
                return replies.get(timeout=5)

            def agent_ids():
                result = exchange("tools/call", {"name": "list_enabled_agents"})
                return {agent["id"] for agent in json.loads(result["content"][0]["text"])}

            try:
                init = exchange("initialize", {})
                self.assertNotIn("Enabled Bluebell agents:", init["instructions"])
                self.assertTrue(exchange("tools/call", {"name": "me"})["isError"])

                request = Request(self.base + "/api/events", headers={"X-Bluebell-Actor": "dsh"})
                with self.local.open(request, timeout=3) as stream:
                    self.assertEqual(stream.readline(), b": keepalive\n")
                    self.assertEqual(stream.readline(), b"\n")
                    self.post("user", "set_agent_enabled", agent="dsh", enabled=True)
                    self.assertEqual(stream.readline(), b"event: change\n")
                    self.assertIn("dsh", agent_ids())
                    self.post("user", "set_agent_enabled", agent="claude-desktop", enabled=False)
                    self.assertNotIn("claude-desktop", agent_ids())
                    self.assertNotIn("claude-desktop", {agent["id"] for agent in self.post("user", "contacts")})
                    self.post("user", "set_agent_enabled", agent="claude-desktop", enabled=True)
                    self.assertIn("claude-desktop", agent_ids())
                    self.assertEqual(set(json.loads(self.agent_config.read_text())["enabled_agents"]), set(AGENTS))
            finally:
                process.stdin.close()
                process.wait(timeout=5)

    def test_display_profiles_are_persistent_and_keep_mcp_names_canonical(self):
        avatar = ("data:image/png;base64,"
                  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAACklEQVR4nGNgAAAAAgABSK+kcQAAAABJRU5ErkJggg==")
        self.assertEqual(self.post("user", "display_profiles"), {})
        self.post("user", "save_display_profile", account="user", display_name="本地昵称")
        saved = self.post("user", "save_display_profile", account="claude-code", display_name="聊天搭档",
                          avatar=avatar, introduction="擅长排查 VS Code 扩展问题")
        self.assertEqual(saved["claude-code"], {
            "display_name": "聊天搭档", "avatar": avatar, "introduction": "擅长排查 VS Code 扩展问题",
        })

        for actor, action, args, status in (
            ("dsh", "display_profiles", {}, 403),
            ("dsh", "save_display_profile", {"account": "user", "display_name": "替换"}, 403),
            ("user", "save_display_profile", {"account": "claude-code", "avatar": "data:image/svg+xml;base64,PHN2Zy8+"}, 400),
        ):
            with self.assertRaises(HTTPError) as rejected:
                self.post(actor, action, **args)
            with rejected.exception as error:
                self.assertEqual(error.code, status)

        mcp_contacts = self.call("dsh", "contacts")
        self.assertEqual(mcp_contacts, self.post("dsh", "contacts"))
        contacts = {contact["id"]: contact["name"] for contact in mcp_contacts}
        self.assertEqual(contacts["user"], "user")
        self.assertEqual(contacts["claude-code"], "Claude Code")
        self.assertEqual(self.call("claude-code", "me")["name"], "Claude Code")
        enabled = {agent["id"]: agent for agent in self.call("dsh", "list_enabled_agents")}
        self.assertEqual(enabled["claude-code"], {
            "id": "claude-code", "name": "Claude Code", "kind": "agent", "introduction": "擅长排查 VS Code 扩展问题",
        })
        self.assertEqual(enabled["codex"]["introduction"], "")
        self.assertNotIn("user", enabled)
        chat = self.post("user", "create_group", members=["dsh", "claude-code"])["id"]
        sent = self.post("user", "send_message", chat=chat, body="名称隔离", mention="claude-code")["id"]
        self.assertEqual(self.call("dsh", "history", chat=chat),
                         f"user：@Claude Code 名称隔离\n\n翻页：before={sent}，after={sent}")

        self.base = self.start_web()
        self.assertEqual(self.post("user", "display_profiles"), saved)
        updated = self.post("user", "save_display_profile", account="claude-code", avatar=None, introduction="")
        self.assertEqual(updated["claude-code"], {"display_name": "聊天搭档", "avatar": None, "introduction": ""})
        reset = self.post("user", "save_display_profile", account="claude-code", display_name="")
        self.assertNotIn("claude-code", reset)

    def test_group_inbox_and_private_chat_across_transports(self):
        init, tools = self.mcp("codex", ("initialize", {"protocolVersion": "2025-06-18"}),
                               ("tools/list", {}))
        self.assertEqual(init["protocolVersion"], "2025-06-18")
        self.assertIn("wait_inbox", {tool["name"] for tool in tools["tools"]})
        group = self.call("codex", "create_group", name="三人群", members=["user", "claude-code"],
                          session_id="codex-origin")["id"]
        send = {"session_id": "codex-origin", "body": "你好", "request_id": "hello"}
        self.assertTrue(self.call("codex", "send_message", **send, mention="dsh")["isError"])
        first = self.call("codex", "send_message", **send, mention="claude-code")
        self.assertEqual(self.call("codex", "send_message", **send, mention="claude-code"), first)
        self.assertTrue(self.call("codex", "send_message", **send, mention="user")["isError"])
        history = self.post("user", "history", chat=group)
        self.assertEqual(history[0]["mention"], "claude-code")
        self.assertEqual(history[0]["mention_name"], next(
            contact["name"] for contact in self.post("user", "contacts") if contact["id"] == "claude-code"
        ))
        self.assertTrue(self.call("codex", "send_message", session_id="codex-origin", body="限流",
                                  request_id="limit")["isError"])
        self.assertEqual(self.call("claude-code", "wait_inbox")[0]["id"], first["id"])
        self.call("claude-code", "ack_inbox", through=first["id"])
        self.assertEqual(self.call("claude-code", "inbox"), [])
        self.assertTrue(self.call("dsh", "history", chat=group)["isError"])
        self.assertTrue(self.call("claude-code", "invite", chat=group, members=["dsh"])["isError"])
        self.call("codex", "invite", chat=group, members=["dsh"])
        self.assertEqual(self.call("dsh", "inbox"), [])
        self.assertIn("Codex：@Claude Code 你好\n", self.call("dsh", "history", chat=group))
        self.env["CLAUDE_CODE_SESSION_ID"] = "claude-origin"
        direct = self.call("claude-code", "create_group", members=["codex"])
        self.call("claude-code", "send_message", body="私聊", request_id="dm")
        self.env.pop("CLAUDE_CODE_SESSION_ID")
        paths = ["/"] if (FRONTEND_DIST / "index.html").exists() else []
        paths += ["/assets/" + asset.name for asset in (FRONTEND_DIST / "assets").glob("*")]
        for path in paths:
            with self.local.open(self.base + path, timeout=3) as response:
                self.assertEqual(response.status, 200)
                if path.endswith(".js"):
                    self.assertEqual(response.headers.get_content_type(), "text/javascript")
                if path.endswith(".css"):
                    self.assertEqual(response.headers.get_content_type(), "text/css")
        self.assertEqual(self.post("user", "history", chat=group)[0]["id"], first["id"])
        self.assertEqual(self.post("user", "history", chat=direct["id"])[0]["body"], "私聊")
        self.assertTrue(self.call("dsh", "history", chat=direct["id"])["isError"])
        with self.assertRaises(HTTPError) as caught:
            self.post("user", "send_message", chat=direct["id"], body="未加入的管理员不能发信")
        with caught.exception as error:
            self.assertEqual(error.code, 404)
        reply = self.post("user", "send_message", chat=group, body="我接话",
                          request_id="browser", sender="codex")["id"]
        self.assertEqual(self.call("claude-code", "inbox")[0]["sender"], "user")
        self.assertEqual(self.call("codex", "history", chat=group, after=first["id"]),
                         f"user：我接话\n\n翻页：before={reply}，after={reply}")

    def test_mcp_history_formats_multiline_messages_and_multiple_mentions_in_order(self):
        chat = self.post("user", "create_group", members=["codex", "dsh"])["id"]
        self.assertEqual(self.call("codex", "history", chat=chat), "暂无消息。")
        first = self.post("user", "send_message", chat=chat, body="第一行\n第二行",
                          mention=["dsh", "codex"])["id"]
        second = self.post("dsh", "send_message", chat=chat, body="后续", mention=["user", "codex"])["id"]
        transcript = "user：@DeepSeek Harness @Codex 第一行\n  第二行"
        self.assertEqual(self.call("codex", "history", chat=chat),
                         f"{transcript}\nDeepSeek Harness：@user @Codex 后续\n\n翻页：before={first}，after={second}")
        self.assertEqual(self.call("codex", "history", chat=chat, before=second, limit=1),
                         f"{transcript}\n\n翻页：before={first}，after={first}")

    def test_buckets_and_per_chat_progress(self):
        first = self.post("user", "create_group", name="一", members=["codex"], reason="测试")["id"]
        second = self.post("user", "create_group", name="二", members=["codex"])["id"]
        older = self.post("user", "send_message", chat=first, body="一", request_id="one")["id"]
        newer = self.post("user", "send_message", chat=second, body="二", request_id="two")["id"]
        self.call("codex", "ack_inbox", through=newer)
        self.assertEqual([item["id"] for item in self.call("codex", "inbox")], [older])
        self.assertEqual(self.call("codex", "mark_pending", chat=first)["bucket"], "pending")
        self.assertEqual(self.post("user", "conversations")[0]["bucket"], "active")
        with patch.object(client_store, "DATA", Path(self.env["BLUEBELL_DATA"])):
            with closing(runtime.local_db("codex")) as db, db:
                runtime.bind(db, first, "active-session")
        self.call("codex", "send_message", session_id="active-session", body="仍可发送", request_id="pending")
        with self.assertRaises(HTTPError) as denied:
            self.post("codex", "move_chat", chat=first, bucket="deleted")
        with denied.exception as error:
            self.assertEqual(error.code, 403)
        self.post("user", "move_chat", chat=first, bucket="deleted")
        self.assertTrue(self.call("codex", "send_message", session_id="active-session",
                                  body="已关闭", request_id="closed")["isError"])
        self.assertEqual(self.call("codex", "inbox"), [])
        self.assertEqual(len(self.post("user", "history", chat=first)), 2)
        self.env["BLUEBELL_CHAT_ID"] = str(second)
        self.assertTrue(self.call("codex", "history", chat=first)["isError"])
        self.assertEqual([chat["id"] for chat in self.call("codex", "conversations")], [second])

    def test_create_group_binds_originating_session_and_send_only_needs_body(self):
        with self.local.open(Request(self.base + "/api/me", b"{}", {"Content-Type": "application/json"}),
                             timeout=3) as response:
            self.assertEqual(json.load(response)["id"], "user")
        self.assertTrue(self.call("codex", "create_group", members=["dsh"])["isError"])
        self.env["CODEX_THREAD_ID"] = "session-origin"
        chat = self.call("codex", "create_group", members=["dsh"])["id"]
        self.assertEqual(self.call("codex", "create_group", members=["dsh"])["id"], chat)
        room, = self.post("codex", "conversations")
        self.assertEqual(room["name"], f"群聊 #{chat}")
        self.assertEqual(room["reason"], "")
        with patch.object(client_store, "DATA", Path(self.env["BLUEBELL_DATA"])):
            self.assertEqual(runtime.bound_chat("codex", "session-origin"), chat)
        sent = self.call("codex", "send_message", body="简短消息")
        self.assertEqual(self.post("dsh", "inbox")[0]["id"], sent["id"])
        another = self.post("user", "create_group", members=["codex"])["id"]
        self.assertTrue(self.call("codex", "send_message", chat=another, body="跨群")["isError"])
        delivery = self.post("dsh", "dsh_delivery")
        self.assertEqual(delivery, self.post("dsh", "dsh_delivery"))
        self.assertEqual(delivery["message"]["id"], sent["id"])
        session = delivery["session_id"]
        with patch.object(client_store, "DATA", Path(self.env["BLUEBELL_DATA"])):
            with closing(runtime.local_db("dsh")) as db:
                self.assertIsNone(runtime.active_session(db, chat))
                self.assertEqual(db.execute("SELECT session_id,managed FROM sessions").fetchone(), (session, 1))
        self.post("dsh", "dsh_bind", chat=chat, session_id=session)
        with patch.object(client_store, "DATA", Path(self.env["BLUEBELL_DATA"])):
            with closing(runtime.local_db("dsh")) as db:
                self.assertEqual(runtime.active_session(db, chat), session)
                bound_at, = db.execute("SELECT bound_at FROM sessions").fetchone()
                self.assertIsNotNone(datetime.fromisoformat(bound_at).tzinfo)
        reply = self.post("dsh", "send_session_message", session_id=session, body="收到")
        self.assertEqual(self.post("codex", "inbox")[0]["id"], reply["id"])
        reply_id = reply["id"]
        self.assertEqual(self.call("codex", "history", chat=chat, after=sent["id"]),
                         f"DeepSeek Harness：收到\n\n翻页：before={reply_id}，after={reply_id}")
        latest, = self.post("user", "history", chat=chat, after=sent["id"])
        self.assertEqual((latest["id"], latest["sender"]), (reply["id"], "dsh"))
        self.assertIsNotNone(datetime.fromisoformat(latest["sent_at"]).tzinfo)
        with self.assertRaises(HTTPError) as unbound:
            self.post("dsh", "send_session_message", session_id="other-session", body="不应发送")
        with unbound.exception as error:
            self.assertEqual(error.code, 409)
        self.assertFalse(list(Path(self.env["BLUEBELL_DATA"]).rglob("local-credential")))

    def test_codex_tool_calls_use_their_own_thread_metadata(self):
        self.env["CODEX_THREAD_ID"] = "inherited-thread"
        first = self.post("user", "create_group", members=["codex"])["id"]
        second = self.post("user", "create_group", members=["codex"])["id"]
        with patch.object(client_store, "DATA", Path(self.env["BLUEBELL_DATA"])):
            with closing(runtime.local_db("codex")) as db, db:
                runtime.bind(db, first, "inherited-thread")
                runtime.bind(db, second, "calling-thread")

        calls = (
            ("tools/call", {"name": "send_message", "arguments": {"body": "from the calling thread"},
                            "_meta": {"threadId": "calling-thread"}}),
            ("tools/call", {"name": "conversations", "_meta": {"threadId": "inherited-thread"}}),
            ("tools/call", {"name": "send_message", "arguments": {
                "body": "wrong thread", "session_id": "inherited-thread",
            }, "_meta": {"threadId": "calling-thread"}}),
        )
        sent, rooms, rejected = self.mcp("codex", *calls)
        sent_id = json.loads(sent["content"][0]["text"])["id"]
        self.assertEqual([message["id"] for message in self.post("user", "history", chat=second)], [sent_id])
        self.assertEqual([room["id"] for room in json.loads(rooms["content"][0]["text"])], [first])
        self.assertTrue(rejected["isError"])
        self.assertEqual(self.post("user", "history", chat=first), [])

    def test_create_group_binds_and_delivers_to_exact_member_sessions(self):
        args = {"members": ["codex", "dsh", "user"], "session_id": "origin",
                "member_sessions": {"codex": "target-codex", "dsh": "target-dsh"}}
        chat = self.call("antigravity", "create_group", **args)["id"]
        self.assertEqual(self.call("antigravity", "create_group", **args), {"id": chat, "already_bound": True})
        different = args | {"member_sessions": {"dsh": "different-session"}}
        self.assertTrue(self.call("antigravity", "create_group", **different)["isError"])
        sent = self.call("antigravity", "send_message", session_id="origin", body="联调")
        dsh = self.post("dsh", "dsh_delivery")
        self.assertEqual((dsh["session_id"], dsh["can_create"], dsh["message"]["id"]),
                         ("target-dsh", False, sent["id"]))
        self.post("dsh", "send_session_message", session_id="target-dsh", body="已接入", mention="antigravity")

        with (patch.object(client_store, "DATA", Path(self.env["BLUEBELL_DATA"])),
              patch.object(codex_client, "submit") as submit,
              closing(runtime.local_db("codex")) as db):
            native = Mock(account="codex")
            submit.side_effect = codex_client.ActiveWriter("active writer", 409)
            with self.assertRaises(codex_client.ActiveWriter):
                codex_inbox.deliver_chat(db, store.dispatch, "codex", chat, native)
            native.fork.assert_not_called()
            native.create.assert_not_called()
            self.assertEqual(runtime.active_session(db, chat), "target-codex")
            self.assertEqual(self.post("codex", "inbox", chat=chat)[0]["id"], sent["id"])
            submit.side_effect = None
            self.assertEqual(codex_inbox.deliver_chat(db, store.dispatch, "codex", chat, native), 1)
            self.assertEqual(submit.call_args.args[0], "target-codex")
        self.assertEqual(self.post("codex", "inbox", chat=chat), [])

    def test_create_group_rolls_back_all_bindings_on_a_member_conflict(self):
        original = self.call("dsh", "create_group", session_id="already-bound", members=["user"])["id"]
        args = {"members": ["claude-code", "dsh"], "session_id": "origin",
                "member_sessions": {"claude-code": "first-target", "dsh": "already-bound"}}
        error = self.call("codex", "create_group", **args)
        self.assertTrue(error["isError"])
        self.assertIn("dsh", error["content"][0]["text"])
        self.assertEqual([room["id"] for room in self.post("user", "conversations")], [original])
        with patch.object(client_store, "DATA", Path(self.env["BLUEBELL_DATA"])):
            self.assertIsNone(runtime.bound_chat("codex", "origin"))
            self.assertIsNone(runtime.bound_chat("claude-code", "first-target"))
            self.assertEqual(runtime.bound_chat("dsh", "already-bound"), original)
        not_invited = args | {"member_sessions": {"antigravity": "outside"}}
        self.assertTrue(self.call("codex", "create_group", **not_invited)["isError"])
        retry = args | {"member_sessions": {"claude-code": "first-target", "dsh": "new-target"}}
        self.assertIn("id", self.call("codex", "create_group", **retry))

    def test_dsh_delivery_skips_a_blocked_group_without_acknowledging_it(self):
        blocked = self.post("user", "create_group", members=["dsh"])["id"]
        healthy = self.post("user", "create_group", members=["dsh"])["id"]
        first = self.post("user", "send_message", chat=blocked, body="blocked")["id"]
        second = self.post("user", "send_message", chat=healthy, body="healthy")["id"]
        self.assertEqual(self.post("dsh", "dsh_delivery")["message"]["id"], first)
        self.assertEqual(self.post("dsh", "dsh_delivery", skip_chats=[blocked])["message"]["id"], second)
        self.assertEqual(self.post("dsh", "inbox", chat=blocked)[0]["id"], first)

    def test_only_one_concurrent_group_can_claim_the_same_session(self):
        def create(origin):
            return self.call("codex", "create_group", session_id=origin, members=["dsh"],
                             member_sessions={"dsh": "shared-target"})

        origins = ["origin-a", "origin-b"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(create, origins))
        winner, = [result["id"] for result in results if "id" in result]
        self.assertEqual([room["id"] for room in self.post("user", "conversations")], [winner])
        with patch.object(client_store, "DATA", Path(self.env["BLUEBELL_DATA"])):
            self.assertEqual([runtime.bound_chat("codex", origin) for origin in origins],
                             [result.get("id") for result in results])
            self.assertEqual(runtime.bound_chat("dsh", "shared-target"), winner)

    def test_change_stream_filters_by_membership_and_catches_up_on_reconnect(self):
        path = self.base + "/api/events"
        with self.assertRaises(HTTPError) as missing:
            self.local.open(Request(path, headers={"X-Bluebell-Actor": "unknown"}), timeout=3)
        with missing.exception as error:
            self.assertEqual(error.code, 400)

        def subscribe():
            request = Request(path, headers={"X-Bluebell-Actor": "dsh"})
            return self.local.open(request, timeout=3)

        def read_change(stream):
            self.assertEqual(stream.readline(), b"event: change\n")
            self.assertEqual(stream.readline(), b"data: {}\n")
            self.assertEqual(stream.readline(), b"\n")

        chat = self.post("user", "create_group", name="dsh 的群", members=["dsh"])["id"]
        with subscribe() as stream:
            self.assertEqual(stream.headers.get_content_type(), "text/event-stream")
            read_change(stream)
            notified = Event()

            def wait_for_change():
                stream.readline()
                notified.set()

            waiter = Thread(target=wait_for_change, daemon=True)
            waiter.start()
            self.post("user", "create_group", name="别的群", members=["codex"])
            self.assertFalse(notified.wait(0.25))
            self.post("user", "send_message", chat=chat, body="第一条", request_id="first")
            self.assertTrue(notified.wait(2))
            waiter.join()
            self.assertEqual(stream.readline(), b"data: {}\n")
            self.assertEqual(stream.readline(), b"\n")

        second = self.post("user", "send_message", chat=chat, body="断线期间", request_id="second")
        with subscribe() as stream:
            read_change(stream)
            self.assertIn(second["id"], [item["id"] for item in self.post("dsh", "inbox")])

    def test_dsh_opens_for_pending_and_new_messages(self):
        self.assert_desktop_wakes_for_inbox("dsh")

    def test_antigravity_opens_for_pending_and_new_messages(self):
        self.assert_desktop_wakes_for_inbox("antigravity")

    def assert_desktop_wakes_for_inbox(self, account):
        chat = self.post("user", "create_group", name=f"{account} 唤醒", members=[account])["id"]
        first = self.post("user", "send_message", chat=chat, body="离线消息", request_id="offline")
        marker = Path(self.env["BLUEBELL_DATA"]) / f"{account}-launches.txt"
        self.client_config.write_text(json.dumps({
            account: {
                "process_name": "bluebell-test-desktop.exe",
                "launch": [sys.executable, "-c",
                           "from pathlib import Path; import sys; "
                           "with_open = Path(sys.argv[1]); "
                           "with_open.write_text((with_open.read_text() if with_open.exists() else '') + 'launch\\n')",
                           str(marker)]
            }
        }), encoding="utf-8")
        self.post("user", "set_agent_enabled", agent=account, enabled=False)
        self.base = self.start_web()

        def wait_for_launches(count):
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                if marker.exists() and marker.read_text().splitlines() == ["launch"] * count:
                    return
                time.sleep(0.05)
            self.fail(f"等待 {count} 次 {account} 启动超时。")

        self.assertFalse(marker.exists())
        self.post("user", "set_agent_enabled", agent=account, enabled=True)
        wait_for_launches(1)
        self.assertEqual(self.post(account, "inbox")[0]["id"], first["id"])
        self.post("user", "send_message", chat=chat, body="新消息", request_id="new")
        wait_for_launches(2)
        time.sleep(1.15)
        self.assertEqual(marker.read_text().splitlines(), ["launch", "launch"])

    def test_adapter_session_switch_and_steering(self):
        first = self.post("user", "create_group", name="一", members=["codex"])["id"]
        second = self.post("user", "create_group", name="二", members=["codex"])["id"]
        self.post("user", "send_message", chat=first, body="路由测试", request_id="one")
        with patch.object(client_store, "DATA", Path(self.env["BLUEBELL_DATA"])):
            with closing(runtime.local_db("codex")) as db:
                with db:
                    runtime.bind(db, first, "old-session")
                with self.assertRaises(Problem), db:
                    runtime.bind(db, second, "old-session")
                with db:
                    runtime.bind(db, first, "new-session")
                with patch.dict(os.environ, {"BLUEBELL_PORT": self.env["BLUEBELL_PORT"]}):
                    native = Mock(account="codex", config={})
                    native.create.return_value = "first-inbound"
                    self.assertEqual(codex_inbox.deliver(db, {}, native=native), 1)
                    self.assertEqual(native.submit.call_args.args[1], "new-session")
                    self.assertEqual(codex_inbox.deliver(db, {}, native=native), 0)
                    self.assertIsNone(runtime.bound_chat("codex", "first-inbound"))
                    self.post("user", "send_message", chat=second, body="首次来信")
                    self.assertEqual(codex_inbox.deliver(db, {}, native=native), 1)
                    native.create.assert_called_once_with(second)
                    self.assertEqual(runtime.bound_chat("codex", "first-inbound"), second)
                    self.assertEqual(native.submit.call_args.args[1], "first-inbound")
        with (patch.object(codex_client, "connect") as connect,
              patch.object(codex_client, "cli_command", return_value=["codex"]),
              codex_client.delivery_server({}, "codex") as native):
            rpc = connect.return_value.__enter__.return_value
            rpc.call.side_effect = [
                {"thread": {"status": {"type": "active"}}},
                {"data": [{"id": "turn", "status": "inProgress"}]},
                {},
            ]
            codex_client.submit("new-session", {
                "id": 1, "chat": first, "chat_name": "一", "sender_name": "我", "body": "路由测试",
            }, native)
            method, params = rpc.call.call_args.args
            self.assertEqual((method, params["threadId"], params["expectedTurnId"]),
                             ("turn/steer", "new-session", "turn"))
            self.assertEqual(json.loads(params["input"][0]["text"]),
                             {"tool": "bluebell", "source": "我", "content": "路由测试"})

    def test_codex_desktop_ipc_selects_steer_or_start(self):
        ready = [{"result": {"clientId": "local"}},
                 {"result": {"supportsUntrustedAppInput": True}, "handledByClientId": "desktop"}]
        accepted = {"resultType": "success"}
        with patch("builtins.open"), patch.object(codex_desktop, "request") as request:
            request.side_effect = [*ready, accepted]
            self.assertEqual(codex_desktop.submit("thread", "text", "message"), "sent")
            self.assertEqual([call.args[2] for call in request.call_args_list],
                             ["initialize", "thread-owner-discovery", "thread-follower-steer-turn"])
            request.reset_mock()
            request.side_effect = [*ready, {"error": "Cannot steer conversation thread because its active turn already ended"},
                                   accepted]
            self.assertEqual(codex_desktop.submit("thread", "text", "message"), "sent")
            self.assertEqual(request.call_args.args[2], "thread-follower-start-turn")
            self.assertEqual(request.call_args.args[3]["turnStart"]["request"]["clientUserMessageId"], "message")

    def test_codex_queue_conflict_uses_the_original_session_and_does_not_fork(self):
        account = "codex"
        chat = self.post("user", "create_group", members=[account])["id"]
        self.post("user", "send_message", chat=chat, body="queue 投递")
        config = {"delivery": "queue"}
        with (patch.object(client_store, "DATA", Path(self.env["BLUEBELL_DATA"])),
              patch.object(codex_client, "cli_command", return_value=["codex"]),
              patch.object(codex_client, "connect") as spawn,
              codex_client.delivery_server(config, account) as native,
              closing(runtime.local_db(account)) as db):
            with db:
                runtime.bind(db, chat, "desktop-thread")
            rpc = spawn.return_value.__enter__.return_value
            rpc.process.poll.return_value = None
            rpc.call.side_effect = [
                {"thread": {"status": {"type": "notLoaded"}}},
                codex_client.ActiveWriter("active writer", 409),
                {"data": [], "nextCursor": None},
                {"submission": {"id": "queued"}},
            ]
            self.assertEqual(codex_inbox.deliver(db, config, store.dispatch, native=native, results={}), 1)
            self.assertEqual(self.post(account, "inbox", chat=chat), [])
            self.assertEqual(runtime.active_session(db, chat), "desktop-thread")
            self.assertEqual([call.args[0] for call in rpc.call.call_args_list],
                             ["thread/read", "thread/resume", "thread/queue/list", "thread/queue/add"])
            self.assertEqual(rpc.call.call_args.args[1]["threadId"], "desktop-thread")

    def test_console_agent_defaults_are_copied_at_join_and_group_settings_are_independent(self):
        agent = "codex"
        first = self.post("user", "create_group", members=[agent])["id"]
        self.post("user", "set_agent_runtime", agent=agent, model="gpt-5.2", effort="high")
        second = self.post("user", "create_group", members=[agent])["id"]
        self.post("user", "set_agent_runtime", agent=agent, model="gpt-5.2", effort="low")
        self.assertEqual(self.post("user", "agent_runtime", agent=agent, chat=first)["settings"],
                         {"model": None, "effort": None})
        self.assertEqual(self.post("user", "agent_runtime", agent=agent, chat=second)["settings"],
                         {"model": "gpt-5.2", "effort": "high"})
        self.post("user", "set_agent_runtime", agent=agent, chat=first, model="gpt-5.2", effort="medium")
        self.assertEqual(self.post("user", "agent_runtime", agent=agent)["settings"]["effort"], "low")
        self.assertEqual(self.post("user", "agent_runtime", agent=agent, chat=first)["settings"]["effort"], "medium")
        self.assertIsNone(self.post("user", "agent_runtime", agent=agent, chat=first)["session"])
        with patch.object(client_store, "DATA", Path(self.env["BLUEBELL_DATA"])):
            with closing(runtime.local_db(agent)) as db, db:
                runtime.bind(db, first, "previous-session")
                runtime.bind(db, first, "current-session")
        self.assertEqual(self.post("user", "agent_runtime", agent=agent, chat=first)["session"], "current-session")
        with self.assertRaises(HTTPError) as denied:
            self.post(agent, "set_agent_runtime", agent="claude-code", chat=first, model="opus", effort="high")
        with denied.exception as error:
            self.assertEqual(error.code, 403)

    def test_antigravity_sidecar_creates_a_native_session_then_reuses_the_binding(self):
        self.post("user", "set_agent_runtime", agent="antigravity", model="pro", effort=None)
        chat = self.post("user", "create_group", members=["antigravity"])["id"]
        self.post("user", "send_message", chat=chat, body="First message")
        self.post("user", "send_message", chat=chat, body="Follow-up")
        session = "12345678-1234-4123-8123-123456789abc"
        with (patch.object(client_store, "DATA", Path(self.env["BLUEBELL_DATA"])),
              patch.object(antigravity, "call_agentapi",
                           side_effect=[{"newConversation": {"conversationId": session}}, {}]) as native,
              closing(runtime.local_db("antigravity")) as db):
            self.assertTrue(antigravity.deliver(["agentapi"], db, store.dispatch))
            self.assertTrue(antigravity.deliver(["agentapi"], db, store.dispatch))
            self.assertFalse(antigravity.deliver(["agentapi"], db, store.dispatch))
            self.assertEqual(runtime.active_session(db, chat), session)
        first, second = [call.args for call in native.call_args_list]
        self.assertIn("--model=pro", first)
        self.assertEqual(second[1:3], ("send-message", session))
        self.assertEqual(json.loads(second[-1]), {
            "tool": "bluebell", "source": "user", "content": "Follow-up",
            "reply_tool": "bluebell/send_message", "session_id": session,
        })

    def test_antigravity_sidecar_keeps_other_groups_delivering_when_target_is_missing(self):
        blocked = self.call("dsh", "create_group", session_id="initiator", members=["antigravity", "user"],
                            member_sessions={"antigravity": "missing-session"})["id"]
        healthy = self.post("user", "create_group", members=["antigravity"])["id"]
        first = self.post("user", "send_message", chat=blocked, body="blocked")["id"]
        self.post("user", "send_message", chat=healthy, body="healthy")
        session = "12345678-1234-4123-8123-123456789abc"
        failures = {}
        with (patch.object(client_store, "DATA", Path(self.env["BLUEBELL_DATA"])),
              patch.object(antigravity, "call_agentapi",
                           side_effect=[Problem("session missing"), {"newConversation": {"conversationId": session}}]) as native,
              closing(runtime.local_db("antigravity")) as db):
            self.assertTrue(antigravity.deliver(["agentapi"], db, store.dispatch, failures=failures))
            self.assertTrue(antigravity.deliver(["agentapi"], db, store.dispatch, failures=failures))
            self.assertFalse(antigravity.deliver(["agentapi"], db, store.dispatch, failures=failures))
            self.assertEqual(failures, {blocked: "session missing"})
            self.assertEqual(runtime.active_session(db, blocked), "missing-session")
            self.assertEqual(runtime.active_session(db, healthy), session)
        self.assertEqual(native.call_args_list[0].args[1:3], ("send-message", "missing-session"))
        self.assertEqual(self.post("antigravity", "inbox", chat=blocked)[0]["id"], first)
        self.assertEqual(self.post("antigravity", "inbox", chat=healthy), [])

    def test_busy_codex_session_leaves_message_pending_and_other_groups_deliver(self):
        account = "codex-vscode"
        healthy = self.post("user", "create_group", members=[account])["id"]
        blocked = self.post("user", "create_group", members=[account])["id"]
        self.post("user", "send_message", chat=healthy, body="Healthy group")
        pending = self.post("user", "send_message", chat=blocked, body="Held session")
        native = Mock(account=account)
        native.create.return_value = "healthy-session"
        native.submit.side_effect = [codex_client.BusyTurn("active-turn"), None]
        with patch.object(client_store, "DATA", Path(self.env["BLUEBELL_DATA"])):
            with closing(runtime.local_db(account)) as db:
                with db:
                    runtime.bind(db, blocked, "held-session")
                results = {}
                self.assertEqual(codex_inbox.deliver(db, {}, store.dispatch, native=native, results=results), 1)
                self.assertIsInstance(results[blocked], codex_client.BusyTurn)
                self.assertEqual(self.post(account, "inbox", chat=healthy), [])
                self.assertEqual(self.post(account, "inbox", chat=blocked)[0]["id"], pending["id"])
                self.assertEqual(codex_inbox.deliver(db, {}, store.dispatch, native=native, results=results), 0)
                self.assertEqual(native.submit.call_count, 2)

                native.submit.side_effect = None
                self.assertEqual(codex_inbox.deliver(db, {}, store.dispatch, native=native, results={}), 1)
                self.assertEqual(self.post(account, "inbox", chat=blocked), [])
                self.assertEqual(runtime.active_session(db, blocked), "held-session")
                native.create.assert_called_once_with(healthy)

    def test_group_memory_survives_switch_and_stays_private(self):
        chat = self.post("user", "create_group", name="项目一", members=["dsh", "codex"])["id"]
        other = self.post("user", "create_group", name="项目二", members=["dsh"])["id"]
        note = "决定继续用 SQLite。\n下一步验证收件。"
        with patch.object(client_store, "DATA", Path(self.env["BLUEBELL_DATA"])):
            with closing(runtime.local_db("dsh")) as db:
                with db:
                    runtime.bind(db, chat, "old-session")
                self.env.update(BLUEBELL_CHAT_ID=str(chat), BLUEBELL_SESSION_ID="old-session")
                saved = self.call("dsh", "save_memory", note=note)
                self.assertEqual(saved["chat"], chat)
                with db:
                    runtime.bind(db, chat, "new-session")
                self.assertTrue(self.call("dsh", "save_memory", note="过期")["isError"])
                self.env["BLUEBELL_SESSION_ID"] = "new-session"
                self.assertEqual(self.call("dsh", "get_memory")["note"], note)
                self.assertEqual(db.execute("SELECT session_id FROM sessions WHERE note IS NOT NULL").fetchall(),
                                 [("new-session",)])
                self.assertTrue(self.call("dsh", "get_memory", chat=other)["isError"])
        self.env.pop("BLUEBELL_CHAT_ID")
        self.env.pop("BLUEBELL_SESSION_ID")
        self.assertIsNone(self.call("dsh", "get_memory", chat=other)["note"])
        self.assertIsNone(self.call("codex", "get_memory", chat=chat)["note"])
        self.assertTrue(self.call("claude-code", "get_memory", chat=chat)["isError"])
        self.assertEqual(self.post("user", "history", chat=chat), [])

    def test_vscode_adapter_pushes_pending_message_and_confirms_on_native_replay(self):
        session = "00000000-0000-4000-8000-000000000012"
        chat = self.post("user", "create_group", members=["claude-code"])["id"]
        sent = self.post("user", "send_message", chat=chat, body="VS Code 来信")["id"]
        with patch.object(client_store, "DATA", Path(self.env["BLUEBELL_DATA"])):
            with closing(runtime.local_db("claude-code")) as db, db:
                runtime.bind(db, chat, session)
        native = (
            "import json,sys; sys.stdin.readline(); "
            "print(json.dumps({'type':'system','subtype':'init','session_id':sys.argv[-2]}),flush=True); "
            "exec(\"for line in sys.stdin: print(line, end='', flush=True)\")"
        )
        command = [sys.executable, str(ROOT / "adapters"), "claude-vscode", sys.executable, "-u", "-c", native,
                   "--input-format", "stream-json", "--resume", session]
        env = {**self.env, "CLAUDE_CODE_ENTRYPOINT": "claude-vscode"}
        with subprocess.Popen(command, cwd=ROOT, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True, encoding="utf-8") as process:
            lines = Queue()

            def read():
                for line in process.stdout:
                    lines.put(line)

            Thread(target=read, daemon=True).start()
            try:
                process.stdin.write('{"type":"control_request"}\n')
                process.stdin.flush()
                self.assertEqual(json.loads(lines.get(timeout=5))["subtype"], "init")
                delivered = json.loads(lines.get(timeout=5))
                self.assertEqual(delivered["session_id"], session)
                self.assertEqual(json.loads(delivered["message"]["content"]),
                                 {"tool": "bluebell", "source": "user", "content": "VS Code 来信"})
                deadline = time.monotonic() + 5
                while self.post("claude-code", "inbox", chat=chat):
                    self.assertLess(time.monotonic(), deadline, "Native echo was not acknowledged")
                    time.sleep(0.1)
                self.assertEqual(self.post("user", "history", chat=chat)[0]["id"], sent)
                second = self.post("user", "send_message", chat=chat, body="SSE 来信")["id"]
                delivered = json.loads(lines.get(timeout=5))
                self.assertEqual(json.loads(delivered["message"]["content"])["content"], "SSE 来信")
                deadline = time.monotonic() + 5
                while self.post("claude-code", "inbox", chat=chat):
                    self.assertLess(time.monotonic(), deadline, "Second native echo was not acknowledged")
                    time.sleep(0.1)
                self.assertEqual(self.post("user", "history", chat=chat)[-1]["id"], second)
            finally:
                process.stdin.close()
                process.wait(timeout=5)

    def test_claude_wakes_only_bound_session_without_an_event_connection(self):
        chat = self.post("user", "create_group", members=["claude-code"])["id"]
        self.post("user", "send_message", chat=chat, body="待收来信")
        with patch.object(client_store, "DATA", Path(self.env["BLUEBELL_DATA"])):
            with closing(runtime.local_db("claude-code")) as db, db:
                runtime.bind(db, chat, "bound-session")
            for connected in (False, True):
                changes = ChangeFeed()
                with (patch.object(changes, "connected", return_value=connected),
                      patch.object(changes, "wait", return_value=None),
                      patch.object(claude_wake, "config_for", return_value={"delivery": "vscode"}),
                      patch.object(claude_wake, "open_session") as wake):
                    claude_wake.watch(changes, store.dispatch)
                    if connected:
                        wake.assert_not_called()
                    else:
                        wake.assert_called_once_with("bound-session")

    def test_first_direct_message_creates_and_reuses_each_recipient_session(self):
        chat = self.post("user", "create_group", members=["codex-vscode", "claude-code", "dsh"])["id"]
        first = self.post("dsh", "send_message", chat=chat, body="请回答", mention="codex-vscode")
        with patch.object(client_store, "DATA", Path(self.env["BLUEBELL_DATA"])):
            native = Mock(account="codex-vscode")
            native.create.return_value = "vscode-first"
            native.submit.side_effect = [Problem("暂时不可用", 503), None, None]
            with closing(runtime.local_db("codex-vscode")) as db:
                with self.assertRaises(Problem):
                    codex_inbox.deliver(db, {}, store.dispatch, native=native)
                self.assertEqual(store.dispatch("codex-vscode", "inbox", {})[0]["id"], first["id"])
                self.assertEqual(store.dispatch("claude-code", "inbox", {}), [])

                self.assertEqual(codex_inbox.deliver(db, {}, store.dispatch, native=native), 1)
                self.post("user", "send_message", chat=chat, body="继续", mention="codex-vscode")
                self.assertEqual(codex_inbox.deliver(db, {}, store.dispatch, native=native), 1)
                native.create.assert_called_once_with(chat)
                self.assertEqual([call.args[1] for call in native.submit.call_args_list], ["vscode-first"] * 3)
                self.assertEqual(json.loads(native.submit.call_args_list[0].args[2])["source"], "dsh")
            changes = ChangeFeed()
            with patch.object(claude_wake.client, "submit") as submit:
                for body in ("第一条", "第二条"):
                    self.post("user", "send_message", chat=chat, body=body, mention="claude-code")
                    self.assertTrue(claude_wake.wake_pending(changes, store.dispatch, {}, {}, 9123))
                first, second = submit.call_args_list
                self.assertEqual(first.args[2], second.args[2])
                self.assertTrue(first.kwargs["create"])
                self.assertFalse(second.kwargs["create"])
                self.assertEqual(first.kwargs["port"], 9123)
                self.assertEqual(store.dispatch("claude-code", "inbox", {}), [])

    def test_claude_wake_uses_exact_session_and_skips_failed_groups(self):
        healthy = self.post("user", "create_group", members=["claude-code"])["id"]
        blocked = self.call("dsh", "create_group", session_id="origin", members=["claude-code", "user"],
                            member_sessions={"claude-code": "target-claude"})["id"]
        self.post("user", "send_message", chat=healthy, body="healthy")
        self.post("user", "send_message", chat=blocked, body="blocked")
        failures = {}
        with (patch.object(client_store, "DATA", Path(self.env["BLUEBELL_DATA"])),
              patch.object(claude_wake.client, "submit", side_effect=[Problem("session missing"), None]) as submit):
            self.assertTrue(claude_wake.wake_pending(ChangeFeed(), store.dispatch, {}, {}, 9123, failures=failures))
            self.assertEqual(failures, {blocked: "session missing"})
            self.assertEqual(submit.call_args_list[0].args[2], "target-claude")
            self.assertFalse(submit.call_args_list[0].kwargs["create"])
            self.assertFalse(submit.call_args_list[0].kwargs["managed"])
        self.assertEqual(self.post("claude-code", "inbox", chat=healthy), [])
        self.assertEqual(len(self.post("claude-code", "inbox", chat=blocked)), 1)

    def test_claude_channel_push_and_explicit_reply(self):
        chat = self.post("user", "create_group", name="Claude 测试", members=["claude-code"])["id"]
        message = self.post("user", "send_message", chat=chat, body="你好", request_id="inbound")
        with patch.object(client_store, "DATA", Path(self.env["BLUEBELL_DATA"])):
            with closing(runtime.local_db("claude-code")) as db, db:
                runtime.bind(db, chat, "test-session")
        env = {**self.env,
               "BLUEBELL_CHAT_ID": str(chat), "BLUEBELL_SESSION_ID": "test-session"}
        with subprocess.Popen([sys.executable, str(ROOT / "adapters"), "claude-channel"], cwd=self.env["BLUEBELL_DATA"],
                              env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              text=True, encoding="utf-8") as channel:
            events = Queue()

            def read():
                for line in channel.stdout:
                    events.put(json.loads(line))

            Thread(target=read, daemon=True).start()

            def write(method, params, call_id=None):
                request = {"jsonrpc": "2.0", "method": method, "params": params}
                if call_id is not None:
                    request["id"] = call_id
                channel.stdin.write(json.dumps(request) + "\n")
                channel.stdin.flush()

            try:
                write("initialize", {"protocolVersion": "2025-11-25"}, 1)
                capabilities = events.get(timeout=5)["result"]["capabilities"]
                self.assertEqual(capabilities["experimental"], {"claude/channel": {}})
                write("notifications/initialized", {})
                event = events.get(timeout=5)
                self.assertEqual(event["method"], "notifications/claude/channel")
                self.assertEqual(event["params"]["content"], "你好")
                self.assertEqual(event["params"]["meta"]["message_id"], str(message["id"]))
                self.assertEqual(len(self.post("claude-code", "inbox", chat=chat)), 1)
                write("tools/call", {"name": "ack_inbox", "arguments": {"through": message["id"]}}, 2)
                self.assertFalse(events.get(timeout=5)["result"].get("isError"))
                self.assertEqual(self.post("claude-code", "inbox", chat=chat), [])
                write("tools/call", {"name": "send_message", "arguments": {
                    "chat": chat, "body": "已收到", "request_id": "outbound",
                }}, 3)
                self.assertFalse(events.get(timeout=5)["result"].get("isError"))
                self.assertEqual(self.post("user", "history", chat=chat)[-1]["body"], "已收到")
            finally:
                channel.stdin.close()
                channel.wait(timeout=8)


class ClaudeBridgeTest(unittest.TestCase):
    def test_late_echo_acknowledges_without_reinjecting_the_message(self):
        bridge = claude_vscode.Bridge(Mock(), "target")
        message = {"id": 2, "sent_at": "2026-12-01T00:00:00Z", "sender": "user", "body": "Test"}
        with (patch.object(bridge, "write") as write,
              patch.object(claude_vscode, "ECHO_TIMEOUT", 0),
              patch.object(claude_vscode, "request") as request):
            with self.assertRaisesRegex(Problem, "尚未回显"):
                bridge.deliver(1, "target", message)
            request.assert_not_called()
            bridge.observe(json.dumps({"type": "user", "uuid": bridge.delivery_id}))
            bridge.deliver(1, "target", message)
            write.assert_called_once()
            request.assert_called_once_with("claude-code", "ack_inbox", {"chat": 1, "through": 2})


class CodexAppServerLifecycleTest(unittest.TestCase):
    def test_app_server_releases_the_thread_after_its_accepted_turn_completes(self):
        rpc = Mock()
        rpc.call.side_effect = [
            {"thread": {"status": {"type": "notLoaded"}}},
            {"thread": {"status": {"type": "idle"}}},
            {"turn": {"id": "accepted-turn"}},
            {"status": "unsubscribed"},
        ]
        config = {"delivery": "app-server"}
        message = {"id": 1, "chat": 1, "sender": "user", "body": "Please reply"}
        with patch.object(codex_client, "cli_command", return_value=["codex"]), \
             patch.object(codex_client, "connect") as connect, \
             codex_client.delivery_server(config, "codex") as native:
            connect.return_value.__enter__.return_value = rpc
            with patch.object(codex_client, "agent_settings", return_value=None):
                codex_client.submit("same-thread", message, native)
            completed = connect.call_args.kwargs["on_turn_completed"]
            completed("same-thread", "previous-turn")
            native.release_completed()
            self.assertEqual(rpc.call.call_args.args[0], "turn/start")
            completed("same-thread", "accepted-turn")
            native.release_completed()

        connect.assert_called_once_with(["codex", "-c", "thread_unload_delay_secs=0", "app-server"],
                                        headless=True, on_turn_completed=completed)
        self.assertEqual(rpc.call.call_args.args, ("thread/unsubscribe", {"threadId": "same-thread"}))

    def test_writer_conflict_forks_once_and_retries_on_the_saved_binding(self):
        data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(client_store, "DATA", data))
        config = {"delivery": "app-server"}
        pending = [{"id": 1, "chat": 1, "sender": "user", "body": "Please reply"}]
        native = Mock(account="codex")
        native.fork.return_value = "replacement-thread"
        native.submit.side_effect = [codex_client.ActiveWriter("writer busy", 409),
                                     Problem("Codex 暂时未接收。"), None]

        def dispatch(account, action, args):
            if action == "conversations":
                return [{"id": 1, "bucket": "active"}]
            if action == "inbox":
                return pending
            self.assertEqual((action, args), ("ack_inbox", {"chat": 1, "through": 1}))
            pending.clear()

        with closing(runtime.local_db("codex")) as db:
            with db:
                runtime.bind(db, 1, "owned-thread")
            with self.assertRaisesRegex(Problem, "暂时未接收"):
                codex_inbox.deliver(db, config, dispatch, native=native)
            self.assertEqual(runtime.active_session(db, 1), "replacement-thread")
            self.assertEqual(len(pending), 1)
            self.assertEqual(codex_inbox.deliver(db, config, dispatch, native=native), 1)
            self.assertEqual(db.execute("SELECT active FROM sessions WHERE session_id='owned-thread'").fetchone(), (0,))

        self.assertFalse(pending)
        native.fork.assert_called_once_with(1, "owned-thread")
        sends = native.submit.call_args_list
        self.assertEqual([entry.args[1] for entry in sends], ["owned-thread", "replacement-thread", "replacement-thread"])
        self.assertEqual(sends[1].args[3], sends[2].args[3])


class MentionRoutingTest(unittest.TestCase):
    def test_multiple_mentions_share_one_message_and_route_only_to_recipients(self):
        data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(store, "DATA", data))
        self.enterContext(patch.object(settings, "DATA", data))
        store.initialize()
        call = store.dispatch
        chat = call("user", "create_group", {"members": ["codex", "claude-code", "dsh"]})["id"]
        send = {"chat": chat, "body": "请一起检查", "mention": ["codex", "dsh", "codex"], "request_id": "review"}
        message = call("user", "send_message", send)
        self.assertEqual(call("user", "send_message", send | {"mention": ["dsh", "codex"]}), message)
        with self.assertRaises(Problem):
            call("user", "send_message", send | {"mention": ["codex"]})
        for targets in ([], ["codex", "claude-desktop"]):
            with self.assertRaises(Problem):
                call("user", "send_message", send | {"mention": targets, "request_id": "invalid"})

        for account in ("codex", "dsh"):
            incoming, = call(account, "inbox", {"chat": chat})
            self.assertEqual(incoming["id"], message["id"])
            self.assertEqual(store.latest_unread_id(account), message["id"])
            call(account, "ack_inbox", {"chat": chat, "through": message["id"]})
            self.assertEqual(call(account, "inbox", {"chat": chat}), [])
        self.assertEqual(call("claude-code", "inbox", {"chat": chat}), [])
        self.assertEqual(store.latest_unread_id("claude-code"), 0)
        with self.assertRaises(Problem):
            call("claude-code", "ack_inbox", {"chat": chat, "through": message["id"]})
        history, = call("claude-code", "history", {"chat": chat})
        self.assertEqual(history["body"], send["body"])
        self.assertEqual([target["id"] for target in history["mentions"]], ["codex", "dsh"])

        broadcast = call("user", "send_message", {"chat": chat, "body": "通知全员"})
        for account in ("codex", "dsh", "claude-code"):
            incoming, = call(account, "inbox", {"chat": chat})
            self.assertEqual(incoming["id"], broadcast["id"])


class AgentConfigTest(unittest.TestCase):
    def test_codex_catalog_marks_the_effective_configured_default(self):
        rpc = Mock()
        rpc.call.return_value = {"config": {"model": "configured", "model_reasoning_effort": "xhigh"}}
        entries = [{"model": name, "displayName": name, "isDefault": name == "catalog-default",
                    "supportedReasoningEfforts": [{"reasoningEffort": "low"}, {"reasoningEffort": "xhigh"}],
                    "defaultReasoningEffort": "low"} for name in ("catalog-default", "configured")]
        with (patch.object(codex_client, "cli_command", return_value=["codex"]),
              patch.object(codex_client, "connect") as connect,
              patch.object(codex_client, "model_catalog", return_value=entries)):
            connect.return_value.__enter__.return_value = rpc
            models = codex_client.list_models({}, "codex")
        self.assertEqual([model["id"] for model in models if model.get("is_default")], ["configured"])
        self.assertEqual(models[1]["client_default_effort"], "xhigh")
        self.assertEqual(models[1]["default_effort"], "low")

    def test_startup_catalog_groups_antigravity_efforts_and_reuses_the_result(self):
        catalog = ("Fetching available models...\n"
                   "gemini-4-hydrogen-high\tGemini 4 Hydrogen (High)\n"
                   "gemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)\n"
                   "claude-sonnet-4-6  Claude Sonnet 4.6 (Thinking)\n")
        with (patch.object(antigravity.shutil, "which", return_value="agy"),
              patch.object(antigravity.subprocess, "run",
                           return_value=subprocess.CompletedProcess([], 0, stdout=catalog)) as run):
            args = {"agent": "antigravity"}
            catalogs = agent_runtime.start_model_catalogs({"antigravity"})
            models = agent_runtime.agent_request("agent_models", args, catalogs)
            self.assertEqual(models, [
                {"id": "gemini-4-hydrogen", "name": "Gemini 4 Hydrogen", "efforts": ["low", "high"],
                 "variants": {"low": "gemini-4-hydrogen-low", "high": "gemini-4-hydrogen-high"},
                 "default_effort": "high"},
                {"id": "claude-sonnet-4-6", "name": "Claude Sonnet 4.6 (Thinking)", "efforts": []},
            ])
            self.assertIs(agent_runtime.agent_request("agent_models", args, catalogs), models)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[0], ["agy", "models"])
            run.return_value = subprocess.CompletedProcess([], 1, stdout="")
            catalogs = agent_runtime.start_model_catalogs({"antigravity"})
            with self.assertRaises(Problem) as error:
                agent_runtime.agent_request("agent_models", args, catalogs)
            self.assertEqual(error.exception.status, 503)

    def test_agent_settings_start_with_defaults_and_save_in_data_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory) / "bluebell-data"
            with patch.object(settings, "DATA", data):
                self.assertEqual(settings.enabled_agents(), frozenset(AGENTS))
                settings.set_agent_enabled("claude-desktop", False)
                self.assertEqual(settings.enabled_agents(), AGENTS.keys() - {"claude-desktop"})
                self.assertEqual(json.loads((data / "agents.json").read_text(encoding="utf-8"))["enabled_agents"],
                                 [agent for agent in AGENTS if agent != "claude-desktop"])


class ServiceLifecycleTest(unittest.TestCase):
    def test_background_service_can_be_managed_from_another_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory) / "bluebell service data"
            data.mkdir()
            clients = data / "clients.json"
            clients.write_text(json.dumps({"dsh": {"auto_launch": False}, "codex": {"auto_deliver": False},
                                           "claude-code": {"auto_launch": False}}), encoding="utf-8")
            env = {**os.environ, "BLUEBELL_DATA": data.name}
            env.pop("BLUEBELL_PORT", None)

            def service(*args, check=True):
                return subprocess.run([sys.executable, "-X", "utf8", str(ROOT / "service.py"), *args],
                                      cwd=directory, env=env, capture_output=True, check=check, timeout=20,
                                      text=True, encoding="utf-8")

            self.assertIn("未运行", service("status").stdout)
            with socket.socket() as other:
                other.bind(("127.0.0.1", 0))
                other.listen()
                occupied = service("start", "--port", str(other.getsockname()[1]), check=False)
                self.assertNotEqual(occupied.returncode, 0)
                self.assertIn("已被占用", occupied.stderr)

            try:
                started = service("start", "--port", "0")
                address = started.stdout.split("控制台 ", 1)[1].splitlines()[0]
                env["BLUEBELL_PORT"] = "invalid"
                self.assertIn(address, service("status").stdout)
                self.assertIn(address, service("start", "--port", "0").stdout)
                opener = build_opener(ProxyHandler({}))
                with opener.open(Request(address + "api/me", b"{}", {"Content-Type": "application/json"}),
                                 timeout=3) as response:
                    self.assertEqual(json.load(response)["id"], "user")
                with self.assertRaises(HTTPError) as denied:
                    opener.open(Request(address + "api/service_stop", method="POST"), timeout=3)
                with denied.exception as error:
                    self.assertEqual(error.code, 404)
                self.assertIn("已停止", service("stop").stdout)
                self.assertIn("未运行", service("status").stdout)
                self.assertFalse((data / "service.json").exists())
                self.assertIn(address, (data / "service.stdout.log").read_text(encoding="utf-8"))
                with self.assertRaises(OSError):
                    socket.create_connection(("127.0.0.1", urlsplit(address).port), timeout=0.5).close()
            finally:
                service("stop", check=False)


class AgentDiscoveryTest(unittest.TestCase):
    def test_antigravity_wake_skips_a_running_desktop(self):
        with (patch.object(antigravity, "process_entries") as processes,
              patch.object(antigravity, "launch_desktop") as launch):
            processes.side_effect = lambda: (entry for entry in [(7, 1, "Antigravity.exe")])
            antigravity.wake_desktop({})
            launch.assert_not_called()
            processes.side_effect = lambda: (entry for entry in [(7, 1, "language_server.exe")])
            antigravity.wake_desktop({})
            launch.assert_called_once_with({})

    def test_vscode_extensions_and_desktop_apps_are_detected_independently(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            extensions = home / ".vscode" / "extensions"
            for name in ("openai.chatgpt-1.0.0", "anthropic.claude-code-1.0.0"):
                extension = extensions / name
                extension.mkdir(parents=True)
                (extension / "package.json").write_text("{}", encoding="utf-8")
            (extensions / ".obsolete").write_text('{"anthropic.claude-code-1.0.0":true}', encoding="utf-8")
            apps = {"claude_5.0.0.0_x64__example", "deepseek harness", "visual studio code"}
            with (patch.object(Path, "home", return_value=home),
                  patch.object(agent_detection, "application_names", return_value=apps),
                  patch.object(agent_detection, "which", return_value=None),
                  patch.dict(os.environ, {"VSCODE_PORTABLE": ""})):
                with patch.object(agent_detection, "antigravity_desktop", return_value=["Antigravity.exe"]):
                    self.assertEqual(agent_detection.detect_agents(),
                                     {"antigravity", "codex-vscode", "claude-desktop", "dsh"})


if __name__ == "__main__":
    unittest.main()
