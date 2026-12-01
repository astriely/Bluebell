"""Cooperatively share the stdin of the App Server started by Codex Desktop."""

from contextlib import suppress
import json
from multiprocessing import AuthenticationError
from multiprocessing.connection import Client, Listener
import os
from pathlib import Path
from queue import Empty, Queue
from secrets import token_bytes
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Lock, Thread
from uuid import uuid4


ENDPOINT = "codex-stdio.json"
ID_PREFIX = "bluebell-stdio:"
MAX_FRAME = 2 * 1024 * 1024
CALL_METHODS = {"thread/read", "thread/start", "thread/resume", "thread/turns/list"}
TURN_METHODS = {"turn/start", "turn/steer"}


class Connection:
    def call(self, method, params):
        from .client import rpc_result

        return rpc_result(method, self._request(method, params))

    def write_turn(self, method, params):
        from shared.settings import Problem

        if self._request(method, params).get("written") is not True:
            raise Problem("Codex 桌面 stdio 未确认写入。", 503)

    def _request(self, method, params):
        from shared.settings import DATA, Problem

        if os.name != "nt":
            raise Problem("Codex 桌面 stdio 目前仅支持 Windows。", 503)
        try:
            (host, port), token = json.loads((DATA / ENDPOINT).read_text(encoding="utf-8"))
            if host != "127.0.0.1" or type(port) is not int or not 1 <= port <= 65535:
                raise ValueError("Codex 桌面 stdio 地址无效。")
            if not isinstance(token, str) or len(token) != 64:
                raise ValueError("Codex 桌面 stdio 连接凭据无效。")
            with Client((host, port), family="AF_INET", authkey=bytes.fromhex(token)) as pipe:
                pipe.send_bytes(json.dumps({"method": method, "params": params}).encode())
                if not pipe.poll(10):
                    raise TimeoutError("Codex 桌面 stdio 未确认写入。")
                response = json.loads(pipe.recv_bytes(MAX_FRAME))
        except (FileNotFoundError, ConnectionRefusedError) as error:
            raise Problem("Codex 桌面 stdio 未连接。请用 Bluebell 的 Codex 启动命令打开。", 503) from error
        except (OSError, EOFError, AuthenticationError, ValueError) as error:
            raise Problem(f"Codex 桌面 stdio 连接失败：{error}", 503) from error
        if "relayError" in response:
            raise Problem(response["relayError"], 503)
        return response


class DesktopRelay:
    def __init__(self, process, directory):
        self.process = process
        self.directory = directory
        self.pending = {}
        self.write_lock = Lock()
        self.pending_lock = Lock()

    def write(self, frame):
        with self.write_lock:
            self.process.stdin.write(frame)
            self.process.stdin.flush()

    def copy_gui_input(self):
        initialized = False
        try:
            for line in sys.stdin.buffer.raw:
                self.write(line)
                if not initialized and _decode(line).get("method") == "initialized":
                    initialized = True
                    Thread(target=self.listen, daemon=True).start()
        except OSError:
            pass
        finally:
            with self.write_lock, suppress(OSError):
                self.process.stdin.close()

    def listen(self):
        token = token_bytes(32)
        endpoint = self.directory / ENDPOINT
        try:
            with Listener(("127.0.0.1", 0), family="AF_INET",
                          authkey=token) as listener:
                self.directory.mkdir(parents=True, exist_ok=True)
                with TemporaryDirectory(dir=self.directory, prefix="codex-stdio-") as temp:
                    state = Path(temp) / ENDPOINT
                    state.write_text(json.dumps([listener.address, token.hex()]), encoding="utf-8")
                    state.replace(endpoint)
                while self.process.poll() is None:
                    try:
                        with listener.accept() as pipe:
                            if pipe.poll(5):
                                response = self.handle(json.loads(pipe.recv_bytes(MAX_FRAME)))
                                pipe.send_bytes(json.dumps(response).encode())
                    except (OSError, EOFError, AuthenticationError, ValueError):
                        continue
        except OSError as error:
            print(f"Bluebell Codex stdio: {error}", file=sys.stderr)

    def handle(self, request):
        method = request.get("method") if isinstance(request, dict) else None
        if (not isinstance(method, str) or method not in CALL_METHODS | TURN_METHODS
                or not isinstance(request.get("params"), dict)):
            return {"relayError": "Codex 桌面 stdio 收到不支持的请求。"}
        request_id = ID_PREFIX + uuid4().hex
        request["id"] = request_id
        reply = None
        if method in CALL_METHODS:
            reply = Queue(maxsize=1)
            with self.pending_lock:
                self.pending[request_id] = reply
        try:
            self.write(json.dumps(request).encode() + b"\n")
            if reply is None:
                return {"written": True}
            return reply.get(timeout=8)
        except (OSError, ValueError) as error:
            return {"relayError": f"Codex 桌面 stdio 写入失败：{error}"}
        except Empty:
            return {"relayError": f"Codex {method} 等待超时。"}
        finally:
            with self.pending_lock:
                self.pending.pop(request_id, None)

    def copy_app_output(self):
        for line in self.process.stdout:
            event = _decode(line)
            request_id = event.get("id")
            if (isinstance(request_id, str) and request_id.startswith(ID_PREFIX)
                    and ("result" in event or "error" in event)):
                with self.pending_lock:
                    reply = self.pending.pop(request_id, None)
                if reply is not None:
                    reply.put_nowait(event)
                continue
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()


def _decode(line):
    try:
        value = json.loads(line)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def launch(config):
    from shared.settings import DATA, Problem
    from ..binaries import cli_command, version
    from ..runtime import BACKGROUND_FLAGS

    if os.name != "nt":
        raise Problem("Codex 桌面 stdio 目前仅支持 Windows。")
    native = Path(cli_command(config, "codex")[0])
    desktop = native.parent.parent / "ChatGPT.exe"
    if not desktop.is_file():
        apps = Path(os.environ["ProgramFiles"]) / "WindowsApps"
        for install in sorted(apps.glob("OpenAI.Codex_*"), key=version, reverse=True):
            desktop = install / "app/ChatGPT.exe"
            native = install / "app/resources/codex.exe"
            if desktop.is_file() and native.is_file():
                break
        else:
            raise Problem("找不到 Codex 桌面执行文件。", 503)
    source = Path(__file__).with_name("stdio_launcher.cs")
    directory = DATA.resolve()
    directory.mkdir(parents=True, exist_ok=True)
    wrapper = directory / "codex-stdio-launcher.exe"
    if not wrapper.is_file() or wrapper.stat().st_mtime_ns < source.stat().st_mtime_ns:
        compiler = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework/v4.0.30319/csc.exe"
        with TemporaryDirectory(dir=directory, prefix="codex-stdio-build-") as temp:
            output = Path(temp) / wrapper.name
            build = subprocess.run([str(compiler), "/nologo", "/target:exe", f"/out:{output}", str(source)],
                                   capture_output=True, timeout=30, creationflags=BACKGROUND_FLAGS)
            if build.returncode:
                raise Problem(f"无法构建 Codex stdio 启动器：{build.stdout.decode(errors='replace')}", 503)
            output.replace(wrapper)
    env = {
        **os.environ,
        "CODEX_CLI_PATH": str(wrapper),
        "BLUEBELL_CODEX_STDIO_NATIVE": str(native),
        "BLUEBELL_CODEX_STDIO_PYTHON": sys.executable,
        "BLUEBELL_CODEX_STDIO_SCRIPT": str(Path(__file__).resolve()),
        "BLUEBELL_CODEX_STDIO_DATA": str(directory),
    }
    subprocess.Popen([str(desktop)], env=env, cwd=config.get("cwd"))


def main():
    args = sys.argv[1:]
    native = os.environ["BLUEBELL_CODEX_STDIO_NATIVE"]
    env = {**os.environ, "CODEX_CLI_PATH": native, "CODEX_APP_RUNTIME_CLI_PATH": native}
    if "app-server" not in args:
        return subprocess.call([native, *args], env=env)
    directory = Path(os.environ["BLUEBELL_CODEX_STDIO_DATA"])
    with subprocess.Popen([native, *args], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
        relay = DesktopRelay(process, directory)
        Thread(target=relay.copy_gui_input, daemon=True).start()
        try:
            relay.copy_app_output()
            return process.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            if process.poll() is None:
                process.terminate()
            return process.wait()


if __name__ == "__main__":
    sys.exit(main())
