"""Launch the Google Antigravity desktop app and deliver through its Sidecar."""

from contextlib import closing
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
from threading import Event
from uuid import UUID

from backend.store import agent_settings
from shared.settings import DATA, ROOT, Problem

from .desktop_wake import watch_inbox
from .host import process_entries
from .runtime import BACKGROUND_FLAGS, bind, config_for, group_mcp, inbox_events, launch, local_db, message_input, request


ACCOUNT = "antigravity"
LOG = logging.getLogger(__name__)


def desktop_command(home=None):
    home = home or Path.home()
    if os.name == "nt":
        local = home / "AppData/Local"
        for base in (Path(os.environ.get("LOCALAPPDATA", local)), local):
            exe = base / "Programs/antigravity/Antigravity.exe"
            if exe.is_file():
                return [str(exe)]
    elif sys.platform == "darwin":
        if any((origin / "Antigravity.app").is_dir() for origin in (Path("/Applications"), home / "Applications")):
            return ["open", "-a", "Antigravity"]
    if command := shutil.which("antigravity"):
        return [command]
    return None


def launch_desktop(config):
    command = config.get("launch") or desktop_command()
    if not command:
        raise Problem("找不到 Google Antigravity 桌面端。可在 Bluebell 的 clients.json 中设置 launch。", 503)
    launch({"launch": command})


def wake_desktop(config):
    name = config.get("process_name") or "antigravity"
    expected = name.casefold().removesuffix(".exe")
    with closing(process_entries()) as processes:
        if any(Path(command).name.casefold().removesuffix(".exe") == expected for _, _, command in processes):
            return
    launch_desktop(config)


def watch(latest_unread, changes):
    try:
        config = config_for(ACCOUNT)
    except KeyError:
        config = {}
    except (OSError, ValueError) as error:
        LOG.warning("无法读取 Antigravity 启动配置：%s", error)
        return
    if config.get("auto_launch", True):
        watch_inbox(ACCOUNT, latest_unread, changes, lambda: wake_desktop(config))


def agentapi_command():
    if os.name != "nt":
        if command := shutil.which("agentapi"):
            return [command]
    elif command := shutil.which("agentapi.exe"):
        return [command]
    desktop = desktop_command()
    if os.name == "nt" and desktop:
        server = Path(desktop[0]).parent / "resources/bin/language_server.exe"
        if server.is_file():
            return [str(server), "agentapi"]
    raise Problem("Antigravity Sidecar 找不到 agentapi。", 503)


def list_models():
    executable = shutil.which("agy")
    if not executable:
        installed = Path.home() / ".gemini/bin" / ("agy.exe" if os.name == "nt" else "agy")
        if not installed.is_file():
            raise Problem("找不到 Antigravity CLI，无法读取当前账号的模型。", 503)
        executable = str(installed)
    try:
        result = subprocess.run([executable, "models"], stdin=subprocess.DEVNULL, capture_output=True,
                                encoding="utf-8", errors="replace", timeout=12, creationflags=BACKGROUND_FLAGS)
    except (OSError, subprocess.SubprocessError) as error:
        raise Problem("无法读取 Antigravity 当前账号的模型。", 503) from error
    if result.returncode:
        raise Problem("Antigravity CLI 未能读取当前账号的模型。", 503)
    models = {}
    for line in result.stdout.splitlines():
        match = re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9._:/@+-]*)(?:\t+| {2,})(\S.*)", line.strip())
        if not match:
            continue
        model_id, name = match.groups()
        variant = re.fullmatch(r"(.+) \((low|medium|high|xhigh|max)\)", name, re.IGNORECASE)
        if variant:
            label, level = variant[1], variant[2].lower()
            suffix = "-" + level
            if model_id.endswith(suffix):
                base = model_id.removesuffix(suffix)
                group = models.setdefault(base, {"id": base, "name": label})
                group.setdefault("variants", {})[level] = model_id
                continue
        models.setdefault(model_id, {"id": model_id, "name": name})
    if not models:
        raise Problem("Antigravity CLI 未返回可用模型。", 503)
    for model in models.values():
        variants = model.get("variants", {})
        model["efforts"] = [level for level in ("low", "medium", "high", "xhigh", "max") if level in variants]
        if variants:
            default = "high" if model["id"] in {"gemini-4-hydrogen", "gemini-4-neon"} else "medium"
            model["default_effort"] = default if default in variants else next(iter(variants))
    return list(models.values())


def call_agentapi(command, *args):
    result = subprocess.run([*command, *args], encoding="utf-8", errors="replace", capture_output=True,
                            timeout=15, creationflags=BACKGROUND_FLAGS)
    output = result.stdout.strip()
    try:
        value = json.loads(output) if output else {}
    except ValueError:
        value = output
    error = value.get("error") if isinstance(value, dict) else None
    if result.returncode or error:
        detail = error or result.stderr.strip() or output or f"退出码 {result.returncode}"
        raise Problem(f"Antigravity 未接受来信：{str(detail)[:240]}", 503)
    return value.get("response", value) if isinstance(value, dict) else value


def conversation_id(result):
    try:
        return str(UUID(result["newConversation"]["conversationId"]))
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise Problem("Antigravity 接受了创建请求，但没有返回可绑定的会话 ID。", 503) from error


DELIVERY_ERRORS = (Problem, OSError, sqlite3.Error, subprocess.SubprocessError)


def deliver_message(command, db, dispatch, message):
    chat = message["chat"]
    with db:
        db.execute("BEGIN IMMEDIATE")
        pending = dispatch(ACCOUNT, "inbox", {"chat": chat, "limit": 1})
        if not pending or pending[0]["id"] != message["id"]:
            return
        row = db.execute("""SELECT session_id, accepted_through FROM sessions
                            WHERE chat=? AND active=1 AND bound_at IS NOT NULL""", (chat,)).fetchone()
        payload = json.loads(message_input(message))
        payload["reply_tool"] = "bluebell/send_message"
        if row:
            payload["session_id"] = row[0]
        text = json.dumps(payload, ensure_ascii=False)
        if not row:
            settings = agent_settings(ACCOUNT, chat) or {}
            options = ["--title=Bluebell · " + message["chat_name"]]
            if model := settings.get("model"):
                options.append("--model=" + model)
            session = conversation_id(call_agentapi(command, "new-conversation", *options, "--", text))
            bind(db, chat, session)
        else:
            session, accepted = row
            if accepted < message["id"]:
                call_agentapi(command, "send-message", session, text)
        db.execute("UPDATE sessions SET accepted_through=MAX(accepted_through,?) WHERE session_id=?",
                   (message["id"], session))
    dispatch(ACCOUNT, "ack_inbox", {"chat": chat, "through": message["id"]})


def deliver(command, db, dispatch=request, *, failures=None):
    pending = dispatch(ACCOUNT, "inbox", {"limit": 1, "skip_chats": list(failures or ())})
    if not pending:
        return False
    message = pending[0]
    try:
        deliver_message(command, db, dispatch, message)
    except DELIVERY_ERRORS as error:
        if failures is None or (isinstance(error, Problem) and error.status == 403):
            raise
        failures[message["chat"]] = str(error)
    return True


def sidecar():
    if not os.environ.get("ANTIGRAVITY_LS_ADDRESS"):
        raise Problem("请从 Antigravity 桌面端启动 Bluebell Sidecar。")
    command = agentapi_command()
    stop = Event()
    with closing(local_db(ACCOUNT)) as db:
        while not stop.is_set():
            with closing(inbox_events(ACCOUNT, stop)) as events:
                for _ in events:
                    failures = {}
                    try:
                        while deliver(command, db, failures=failures):
                            pass
                    except DELIVERY_ERRORS as error:
                        if isinstance(error, Problem) and error.status == 403:
                            continue
                        failures[None] = str(error)
                    for error in failures.values():
                        print(error, file=sys.stderr, flush=True)
                    if failures:
                        stop.wait(5)
                        break


def setup(port):
    env = {"BLUEBELL_PORT": str(port), "BLUEBELL_DATA": str(DATA.resolve())}
    return {
        "mcp_config": {"mcpServers": {"bluebell": {
            **group_mcp(ACCOUNT, 0, port),
            "env": {**env, "BLUEBELL_AGENT": ACCOUNT},
        }}},
        "sidecar": {
            "display_name": "Bluebell",
            "command": sys.executable,
            "args": ["-X", "utf8", str(ROOT / "adapters"), ACCOUNT, "sidecar"],
            "env": env,
        },
        "config": {"sidecars": {"bluebell": {"enabled": True, "projectId": "<Antigravity project ID>"}}},
    }
