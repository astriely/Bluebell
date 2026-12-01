"""Model preferences and native session links for the local console."""

from concurrent.futures import Future
from contextlib import closing
import os
import re
import subprocess
import sys
from threading import Thread
from uuid import UUID

from adapters import antigravity
from adapters.claude_code.wake import open_session as open_claude_session
from adapters.codex.client import list_models
from adapters.runtime import active_session, config_for, local_db
from shared.settings import AGENTS, Problem, number, string

from .store import agent_settings, database, require_member, save_agent_settings


CODEX = {"codex", "codex-vscode"}
SESSION_CLIENTS = CODEX | {"claude-code", "claude-desktop", "dsh"}
EFFORTS = {
    "codex": ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"),
    "codex-vscode": ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"),
    "claude-code": ("low", "medium", "high", "xhigh", "max"),
    "dsh": (),
}
CLAUDE_MODELS = [{"id": model, "name": model.capitalize()} for model in ("haiku", "sonnet", "opus")]


def detect_model_catalog(agent):
    if agent == "antigravity":
        return antigravity.list_models()
    try:
        return list_models(config_for(agent), agent)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        raise Problem("无法读取客户端的模型列表。", 503) from error


def start_model_catalogs(installed):
    def load(agent, catalog):
        try:
            catalog.set_result(detect_model_catalog(agent))
        except Exception as error:
            catalog.set_exception(error)

    catalogs = {}
    for agent in installed & (CODEX | {"antigravity"}):
        catalog = catalogs[agent] = Future()
        Thread(target=load, args=(agent, catalog), daemon=True).start()
    return catalogs


def agent_request(action, args, model_catalogs):
    agent = string(args.get("agent"), 40)
    if agent not in AGENTS:
        raise Problem("找不到 Agent。", 404)
    chat = number(args["chat"], 1) if "chat" in args else None
    if chat is not None:
        with database() as db:
            require_member(db, agent, chat)

    if action == "agent_models":
        catalog = model_catalogs.get(agent)
        if catalog is not None:
            try:
                return catalog.result(timeout=15)
            except TimeoutError as error:
                raise Problem("启动时的模型检测还在进行。", 503) from error
        return CLAUDE_MODELS if agent == "claude-code" else []
    if action == "set_agent_runtime":
        if agent not in EFFORTS and agent != "antigravity":
            raise Problem("该客户端暂未提供 Bluebell 可用的模型设置接口。", 409)
        model = string(args["model"], 128) if args.get("model") is not None else None
        if model and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]*", model):
            raise Problem("模型 ID 格式无效。")
        effort = args.get("effort")
        if effort is not None:
            effort = string(effort, 64)
            if agent != "dsh" and effort not in EFFORTS.get(agent, ()):
                raise Problem("请选择有效的思考强度。")
        return save_agent_settings(agent, chat, model, effort)
    if action == "open_agent_session":
        if chat is None:
            raise Problem("请选择群聊。")
        with closing(local_db(agent)) as db:
            session = active_session(db, chat)
        if not session:
            raise Problem("该 Agent 还没有绑定 session。", 409)
        return open_agent_session(agent, session)
    if action == "open_agent_client":
        if agent != "antigravity":
            raise Problem("此客户端使用 session 跳转。", 409)
        try:
            try:
                config = config_for(agent)
            except KeyError:
                config = {}
            antigravity.launch_desktop(config)
        except (OSError, ValueError) as error:
            raise Problem("无法打开 Google Antigravity 桌面端。", 503) from error
        return {}

    settings = agent_settings(agent, chat) or {"model": None, "effort": None}
    result = {"settings": settings, "efforts": EFFORTS.get(agent), "can_model": agent in EFFORTS or agent == "antigravity",
              "can_launch": agent == "antigravity",
              "session": None, "can_open": False}
    if chat is not None:
        with closing(local_db(agent)) as db:
            result["session"] = active_session(db, chat)
        result["can_open"] = agent in SESSION_CLIENTS
    return result


def open_agent_session(agent, session):
    try:
        if agent == "claude-code":
            open_claude_session(session)
        elif agent in SESSION_CLIENTS:
            session = str(UUID(session))
            uri = {"codex": f"codex://threads/{session}", "codex-vscode": f"vscode://openai.chatgpt/local/{session}",
                   "claude-desktop": f"claude://claude.ai/chat/{session}", "dsh": "dsh://open"}[agent]
            if os.name == "nt":
                os.startfile(uri)
            else:
                subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", uri])
        else:
            raise Problem("该客户端暂未提供直接打开 session 的接口。", 409)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise Problem(f"无法打开 {AGENTS[agent]} 的 session。", 503) from error
    return {"session": session}
