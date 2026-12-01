"""Deliver a user prompt using Claude Code's native session commands."""

import json
import subprocess

from shared.settings import ROOT, Problem

from ..binaries import cli_command
from ..runtime import BACKGROUND_FLAGS, group_mcp, message_input


ACCOUNT = "claude-code"


def submit(config, chat, session, message, *, port=None, create=False, managed=False):
    server = group_mcp(ACCOUNT, chat, port, session)
    server["env"]["BLUEBELL_CLAUDE_BACKGROUND"] = "1"
    mcp = {"mcpServers": {"bluebell": server}}
    command = [*cli_command(config, ACCOUNT), "--print", "--output-format", "json",
               "--allowedTools", "mcp__bluebell__send_message",
               "--mcp-config", json.dumps(mcp, ensure_ascii=True)]
    if model := config.get("default_model"):
        command.extend(("--model", model))
    if effort := config.get("default_effort"):
        command.extend(("--effort", effort))
    text = message_input(message)
    cwd = config.get("cwd", str(ROOT))

    for flag in ("--session-id",) if create else ("--resume", "--session-id"):
        result = subprocess.run([*command, flag, session], input=text, capture_output=True,
                                encoding="utf-8", errors="replace", cwd=cwd, timeout=300,
                                creationflags=BACKGROUND_FLAGS)
        try:
            event = json.loads(result.stdout)
        except ValueError:
            event = {}
        if not isinstance(event, dict):
            event = {}
        if (result.returncode == 0 and event.get("type") == "result"
                and event.get("subtype") == "success" and event.get("session_id") == session):
            return
        errors = event.get("errors")
        diagnostic = result.stderr.strip()
        if not diagnostic and isinstance(errors, list):
            diagnostic = "\n".join(map(str, errors)).strip()
        if (flag == "--resume" and managed
                and f"No conversation found with session ID: {session}" in diagnostic):
            continue
        detail = diagnostic.splitlines()[-1][:240] if diagnostic else f"退出码 {result.returncode}"
        raise Problem(f"Claude Code 未完成 Bluebell 输入：{detail}", 503)
