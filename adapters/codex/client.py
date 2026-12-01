"""Submit a local user input via the installed Codex client."""

from contextlib import contextmanager, ExitStack
import json
import logging
from queue import Empty, Queue
import subprocess
from threading import Lock, Thread
import time
from uuid import NAMESPACE_URL, uuid5

from shared.settings import ROOT, Problem
from backend.store import agent_settings

from ..binaries import cli_command
from ..runtime import BACKGROUND_FLAGS, group_mcp, message_input


class MissingThread(Problem):
    pass


class ActiveWriter(Problem):
    pass


class BusyTurn(Problem):
    def __init__(self, turn):
        super().__init__("Codex 正在处理上一轮。", 409)
        self.turn = turn


def rpc_result(method, event):
    if "error" in event:
        error = event["error"]["message"]
        if method == "thread/resume" and error.startswith("no rollout found for thread id "):
            raise MissingThread(f"Codex {method}：{error}")
        if "already has an active writer" in error:
            raise ActiveWriter(f"Codex {method}：{error}", 409)
        raise Problem(f"Codex {method}：{error}")
    return event["result"]


class CodexRPC:
    def __init__(self, process, headless=False, on_turn_completed=None):
        self.process = process
        self.headless = headless
        self.on_turn_completed = on_turn_completed
        self.next_id = 0
        self.responses = Queue()
        self.write_lock = Lock()
        Thread(target=self.read, daemon=True).start()

    def read(self):
        try:
            for line in self.process.stdout:
                event = json.loads(line)
                if "id" in event and ("result" in event or "error" in event):
                    self.responses.put(event)
                elif self.on_turn_completed and event.get("method") == "turn/completed":
                    params = event["params"]
                    self.on_turn_completed(params["threadId"], params["turn"]["id"])
                elif self.headless and "id" in event and "method" in event:
                    self.write({"id": event["id"], "error": {
                        "code": -32601, "message": "This background session has no interactive approval UI.",
                    }})
        except (OSError, ValueError):
            pass
        finally:
            self.responses.put(None)

    def write(self, value):
        with self.write_lock:
            self.process.stdin.write(json.dumps(value) + "\n")
            self.process.stdin.flush()

    def call(self, method, params):
        self.next_id += 1
        self.write({"id": self.next_id, "method": method, "params": params})
        deadline = time.monotonic() + 8
        try:
            while event := self.responses.get(timeout=max(0, deadline - time.monotonic())):
                if event["id"] != self.next_id:
                    continue
                return rpc_result(method, event)
        except Empty as error:
            raise Problem(f"Codex {method} 等待超时。") from error
        raise Problem("Codex 本地连接已关闭。")


@contextmanager
def connect(command, *, headless=False, on_turn_completed=None):
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                          creationflags=BACKGROUND_FLAGS) as process:
        try:
            client = CodexRPC(process, headless=headless, on_turn_completed=on_turn_completed)
            client.call("initialize", {"clientInfo": {"name": "bluebell", "version": "0.2.0"},
                                       "capabilities": {"experimentalApi": True}})
            client.write({"method": "initialized", "params": {}})
            yield client
        finally:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=5)


class LocalServer(ExitStack):
    def __init__(self, config, account, port=None, *, notify=None):
        super().__init__()
        self.config = config
        self.account = account
        self.port = port
        self.connection = None
        self.notify = notify
        self.completed = Queue()
        self.active_turns = {}

    def rpc(self):
        if self.connection is None or self.connection.process.poll() is not None:
            self.close()
            self.active_turns.clear()
            command = cli_command(self.config, self.account)
            command = [*command, "-c", "thread_unload_delay_secs=0", "app-server"]
            try:
                self.connection = self.enter_context(connect(
                    command, headless=True, on_turn_completed=self.record_completion,
                ))
            except FileNotFoundError as error:
                raise Problem(f"无法启动 {self.account} 的命令行程序：{command[0]}", 503) from error
        return self.connection

    def create(self, chat, *, title=None):
        rpc = self.rpc()
        session = new_session(self.config, chat, account=self.account, rpc=rpc, port=self.port)
        if title:
            rpc.call("thread/name/set", {"threadId": session, "name": title})
        return session

    def fork(self, chat, session):
        rpc = self.rpc()
        settings = group_model(self.config, self.account, chat, rpc)
        result = rpc.call("thread/fork", {
            "threadId": session, "excludeTurns": True,
            **session_options(self.account, chat, self.port, settings),
        })
        return result["thread"]["id"]

    def submit(self, chat, session, text, message_id):
        rpc = self.rpc()
        settings = group_model(self.config, self.account, chat, rpc)
        try:
            turn = submit_rpc(rpc, session, text, message_id,
                              session_options(self.account, chat, self.port, settings),
                              settings=settings, mode=delivery_mode(self.config))
        except ActiveWriter:
            raise
        except BusyTurn as busy:
            self.active_turns[session] = busy.turn
            raise
        except (OSError, Problem):
            if session not in self.active_turns:
                self.unsubscribe(rpc, session)
            raise
        self.active_turns[session] = turn
        return turn

    def enqueue(self, session, text, message_id):
        rpc = self.rpc()
        thread = {"threadId": session}
        cursor = None
        while True:
            page = rpc.call("thread/queue/list", {**thread, "cursor": cursor})
            if any(item["clientUserMessageId"] == message_id for item in page["data"]):
                return
            cursor = page.get("nextCursor")
            if not cursor:
                break
        rpc.call("thread/queue/add", user_input(session, text, message_id))

    def record_completion(self, session, turn):
        self.completed.put((session, turn))
        if self.notify is not None:
            self.notify()

    def release_completed(self):
        while True:
            try:
                session, turn = self.completed.get_nowait()
            except Empty:
                return
            self.release_turn(session, turn)

    def finish_turns(self):
        while self.active_turns:
            try:
                session, turn = self.completed.get(timeout=1)
            except Empty:
                if self.connection.process.poll() is not None:
                    raise Problem("Codex App Server 在轮次结束前退出。", 503)
                continue
            self.release_turn(session, turn)

    def release_turn(self, session, turn):
        if self.active_turns.get(session) == turn:
            del self.active_turns[session]
            self.unsubscribe(self.connection, session)

    def unsubscribe(self, rpc, session):
        try:
            rpc.call("thread/unsubscribe", {"threadId": session})
        except (OSError, Problem) as error:
            logging.warning("Bluebell 未能退订 %s 的 Codex 会话：%s", self.account, error)


def delivery_server(config, account, port=None, *, notify=None):
    return LocalServer(config, account, port, notify=notify)


def delivery_mode(config):
    return "queue" if config.get("delivery") == "queue" else "steer"


def list_models(config, account):
    with connect([*cli_command(config, account), "app-server"], headless=True) as rpc:
        default = client_model_defaults(config, rpc)
        models = []
        for model in model_catalog(rpc):
            entry = {"id": model["model"], "name": model["displayName"],
                     "efforts": [option["reasoningEffort"] for option in model["supportedReasoningEfforts"]],
                     "default_effort": model["defaultReasoningEffort"]}
            is_default = entry["id"] == default["model"] if default["model"] else model.get("isDefault")
            if is_default:
                entry.update(is_default=True, client_default_effort=default["effort"] or entry["default_effort"])
            models.append(entry)
        if default["model"] and not any(entry.get("is_default") for entry in models):
            models.append({"id": default["model"], "name": default["model"], "is_default": True,
                           "efforts": [default["effort"]] if default["effort"] else [],
                           "client_default_effort": default["effort"]})
        return models


def model_catalog(rpc, *, hidden=False):
    cursor = None
    while True:
        page = rpc.call("model/list", {"cursor": cursor, "includeHidden": hidden})
        yield from page["data"]
        cursor = page.get("nextCursor")
        if not cursor:
            return


def user_input(session, text, message_id):
    return {"threadId": session, "clientUserMessageId": message_id,
            "input": [{"type": "text", "text": text}]}


def submit_rpc(rpc, session, text, message_id, resume_options, *, settings, mode):
    thread = {"threadId": session}
    try:
        status = rpc.call("thread/read", thread)["thread"]["status"]["type"]
    except Problem as error:
        if "thread not loaded:" not in str(error):
            raise
        status = "notLoaded"
    if status == "notLoaded":
        status = rpc.call("thread/resume", {**thread, **resume_options})["thread"]["status"]["type"]
    params = user_input(session, text, message_id)
    if status == "idle":
        return rpc.call("turn/start", params | {key: value for key, value in settings.items() if value})["turn"]["id"]
    if status != "active":
        raise Problem(f"Codex 会话暂时无法接收消息（{status}）。")
    turns = rpc.call("thread/turns/list", {**thread, "limit": 1, "itemsView": "notLoaded"})["data"]
    if not turns or turns[0]["status"] != "inProgress":
        raise Problem("Codex 轮次刚发生变化，请重试投递。", 409)
    turn_id = turns[0]["id"]
    if mode == "queue":
        raise BusyTurn(turn_id)
    params["expectedTurnId"] = turn_id
    rpc.call("turn/steer", params)
    return turn_id


def submit(session, message, native):
    text = message_input(message)
    key = json.dumps(["bluebell", session, message["id"], message.get("sent_at"), text])
    message_id = str(uuid5(NAMESPACE_URL, key))
    try:
        native.submit(message["chat"], session, text, message_id)
    except ActiveWriter:
        if delivery_mode(native.config) != "queue":
            raise
        native.enqueue(session, text, message_id)


def group_config(account, chat, port):
    server = group_mcp(account, chat, port)
    server["tools"] = {name: {"approval_mode": "approve"} for name in ("get_memory", "send_message")}
    return {"mcp_servers.bluebell": server}


def client_model_defaults(config, rpc):
    model = config.get("default_model")
    effort = config.get("default_effort")
    if not model:
        native = rpc.call("config/read", {"cwd": config.get("cwd", str(ROOT))})["config"]
        model = native.get("model")
        effort = effort or native.get("model_reasoning_effort")
    return {"model": model, "effort": effort}


def group_model(config, account, chat, rpc):
    saved = agent_settings(account, chat)
    settings = {key: (saved or {}).get(key) or config.get("default_" + key) for key in ("model", "effort")}
    if saved is None or all(settings.values()):
        return settings
    if not settings["model"]:
        default = client_model_defaults(config, rpc)
        settings["model"] = default["model"]
        settings["effort"] = settings["effort"] or default["effort"]
    if not all(settings.values()):
        for model in model_catalog(rpc, hidden=True):
            matches = (settings["model"] == model["model"] if settings["model"] else model["isDefault"])
            if matches:
                settings["model"] = model["model"]
                settings["effort"] = settings["effort"] or model["defaultReasoningEffort"]
                break
    return settings


def session_options(account, chat, port, settings):
    params = {"config": group_config(account, chat, port)}
    if settings["model"]:
        params["model"] = settings["model"]
    if settings["effort"]:
        params["config"]["model_reasoning_effort"] = settings["effort"]
    return params


def new_session(config, chat, *, account="codex", rpc, port=None):
    params = {"cwd": config.get("cwd", str(ROOT)),
              **session_options(account, chat, port, group_model(config, account, chat, rpc))}
    return rpc.call("thread/start", params)["thread"]["id"]
