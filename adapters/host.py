"""Identify the client that launched a local stdio MCP process."""

import os
from pathlib import PurePosixPath
import subprocess

from shared.settings import AGENTS, Problem


def process_entries():
    if os.name == "nt":
        from .dsh.windows import process_entries as windows_entries
        yield from windows_entries()
        return
    listing = subprocess.check_output(["ps", "-ax", "-o", "pid=,ppid=,comm="], text=True, timeout=3)
    for line in listing.splitlines():
        fields = line.split(maxsplit=2)
        if len(fields) == 3:
            pid, parent, command = fields
            yield int(pid), int(parent), command


def identify_host(processes, parent):
    visited = set()
    codex = False
    while parent in processes and parent not in visited:
        visited.add(parent)
        parent, command = processes[parent]
        name = PurePosixPath(command.replace("\\", "/")).name
        executable = name.casefold().removesuffix(".exe")
        if executable == "codex":
            codex = True
            continue
        if codex:
            if executable in {"code", "code - insiders", "code-insiders"}:
                return "codex-vscode"
            continue
        if executable in {"dsh", "deepseek harness"}:
            return "dsh"
        if executable in {"antigravity", "google antigravity"}:
            return "antigravity"
        if executable == "claude":
            return "claude-desktop" if name in {"Claude", "Claude.exe"} else "claude-code"
    return "codex" if codex else None


def resolve_agent():
    explicit = os.environ.get("BLUEBELL_AGENT")
    if explicit:
        if explicit not in AGENTS:
            raise Problem(f"未知的 BLUEBELL_AGENT：{explicit}。")
        return explicit
    try:
        processes = {pid: (parent, name) for pid, parent, name in process_entries()}
        agent = identify_host(processes, os.getppid())
    except (OSError, subprocess.SubprocessError):
        agent = None
    if agent:
        return agent
    if os.environ.get("CODEX_THREAD_ID"):
        return "codex"
    raise Problem("无法识别 MCP 宿主。请在客户端的 MCP 环境变量里设置 BLUEBELL_AGENT。")
