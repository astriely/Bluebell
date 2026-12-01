"""Command-line controls and process entry points for Agent adapters."""

import argparse
from contextlib import closing
import json
import os
import subprocess
import time
from uuid import UUID

from shared.settings import AGENTS, Problem, require_enabled_agent

from . import mcp_server
from . import antigravity
from .binaries import cli_command
from .claude_code import channel, vscode
from .codex.client import delivery_server
from .codex.inbox import deliver
from .runtime import bind, config_for, launch, local_db, request


def control(args):
    account = args.account
    if account == "antigravity" and args.command == "setup":
        print(json.dumps(antigravity.setup(args.port), ensure_ascii=True, indent=2))
        return
    require_enabled_agent(account)
    if account == "antigravity" and args.command == "sidecar":
        return antigravity.sidecar()
    if args.command == "launch":
        if account == "antigravity":
            try:
                config = config_for(account)
            except KeyError:
                config = {}
            antigravity.launch_desktop(config)
            return
        config = config_for(account)
        if account == "codex" and config.get("launch") == ["codex", "app"]:
            config = {**config, "launch": [*cli_command(config, account), "app"]}
        launch(config)
        return
    if args.command == "sync":
        print(json.dumps(request(account, "conversations", {}), ensure_ascii=False, indent=2))
        return
    with closing(local_db(account)) as db:
        if args.command in {"bind", "new-session"}:
            chats = request(account, "conversations", {})
            room = next((chat for chat in chats if chat["id"] == args.chat and chat["bucket"] != "deleted"), None)
            if room is None:
                raise Problem("群聊不存在或已删除。")
            if args.command == "new-session":
                with delivery_server(config_for(account), account) as server:
                    session = server.create(args.chat, title="Bluebell · " + room["name"])
            elif account in {"codex", "codex-vscode"}:
                session = str(UUID(args.session))
            else:
                session = args.session
            with db:
                bind(db, args.chat, session)
                if args.command == "new-session":
                    db.execute("UPDATE sessions SET managed=1 WHERE session_id=?", (session,))
            print(session)
            return

        config = config_for(account)
        if args.command == "deliver-once":
            with delivery_server(config, account) as server:
                count = deliver(db, config, native=server)
                server.finish_turns()
            print(count)
            return

        offline = False
        with delivery_server(config, account) as server:
            while True:
                try:
                    server.release_completed()
                    count = deliver(db, config, native=server)
                    offline = False
                except Problem as error:
                    if error.status != 503:
                        raise
                    if not offline:
                        print(error, flush=True)
                        offline = True
                    count = 0
                if not count:
                    time.sleep(1.5)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Bluebell Agent 适配器")
    entries = parser.add_subparsers(required=True)
    entries.add_parser("mcp", help="启动 MCP 服务").set_defaults(run=lambda _: mcp_server.main())
    entries.add_parser("claude-channel", help="启动 Claude Code Channel").set_defaults(run=lambda _: channel.main())
    wrapper = entries.add_parser("claude-vscode", help="启动 VS Code 的 Claude Code 桥接进程")
    wrapper.add_argument("executable")
    wrapper.add_argument("arguments", nargs=argparse.REMAINDER)
    wrapper.set_defaults(run=lambda args: vscode.main(args.executable, args.arguments))

    for account in AGENTS:
        entry = entries.add_parser(account)
        entry.set_defaults(run=control, account=account)
        commands = entry.add_subparsers(dest="command", required=True)
        commands.add_parser("launch")
        commands.add_parser("sync")
        if account == "antigravity":
            setup = commands.add_parser("setup")
            setup.add_argument("--port", type=int, default=int(os.environ.get("BLUEBELL_PORT", "8765")))
            commands.add_parser("sidecar")
        binding = commands.add_parser("bind")
        binding.add_argument("chat", type=int)
        binding.add_argument("session")
        if account == "codex":
            creation = commands.add_parser("new-session")
            creation.add_argument("chat", type=int)
            commands.add_parser("deliver-once")
            commands.add_parser("listen")

    args = parser.parse_args(argv)
    try:
        return args.run(args)
    except (Problem, OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")
    except KeyboardInterrupt:
        return 130
